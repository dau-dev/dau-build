"""The shell top of a sort job: a table of 16-byte quad rows sorted in the
platform's memory by a sort engine, behind the same register window, identity
block and handle table as a scan composition.

A sort design has no lanes. The engine owns both memory masters at the feed
width: it reads the table, writes sorted runs to one region, and merges them
back and forth between two regions until one run is left. So nothing here
fans a scan out or muxes record writers; the top is the register process, the
handle table, and the engine.

Every address a job names is a handle. The host installs three (the table
and the two regions), names them in ``JOB_HANDLE_*`` and the sort block's
region registers, writes the table's length in bytes to ``INPUT_LENGTH`` and
starts the job. The top resolves the three in turn and starts the engine only
when all three answer; a refused handle refuses the job before a beat is
read. When the job is done ``SORT_RESULT`` says which region holds the sorted
rows and how many passes it took, or which of the three handles was refused.

Like :mod:`dau_build.scan_composition` this is data in, text out: the caller
describes the job as a :class:`SortJob` and supplies the engine's HDL to the
build.
"""

from __future__ import annotations

from typing import Literal

from ccflow import BaseModel
from pydantic import ConfigDict

from dau_build.scan_composition import (
    HANDLE_CONTROL_FREE_BIT,
    HANDLE_CONTROL_INSTALL_BIT,
    RegisterLayout,
    ScanCompositionError,
    _axi_lite_decode_assigns_sv,
    _axi_lite_decode_wires_sv,
    _axi_lite_register_process_sv,
    _identity_registers_instance_sv,
    _m_axi_read_ports_sv,
    _m_axi_write_ports_sv,
    _register_localparams_sv,
    _s_axi_lite_ports_sv,
    generate_shell_handle_table_v,
    handle_table_index_width,
)

__all__ = ("SORT_FAULT_MEMORY", "SortJob", "SortRegisterLayout", "generate_sort_job_top_sv")

# The job error code for a memory response that was not OKAY during a sort.
# Beside the shell's other codes at the top of the 8-bit space: 0xFE is a bad
# length and 0xFD to 0xFB are the handle table's refusals.
SORT_FAULT_MEMORY = 0xFA

_DEFAULT_GENERATED_BY = "dau_build.sort_job.generate_sort_job_top_sv"
# the engine's read and write bursts, which bound what the block design is told
_READ_BURST_BEATS = 4
_WRITE_BURST_BEATS = 16
_ROW_BYTES = 16


class SortRegisterLayout(BaseModel):
    """Window-relative offsets of the registers only a sort top decodes.
    They sit at 0x800, above the lane block a scan top puts at 0x100, so no
    address means one thing on a scan design and another on a sort design."""

    model_config = ConfigDict(frozen=True)

    # bytes of sorted rows in the result region, once the job is done
    result_length_low: int = 0x07C
    region_a_handle_id: int = 0x800
    region_a_handle_generation: int = 0x804
    region_b_handle_id: int = 0x808
    region_b_handle_generation: int = 0x80C
    # read only: bit 0 says region B holds the result (region A otherwise),
    # bits [15:8] the passes the job took, bits [17:16] the handle a refused
    # job stopped on (0 the table, 1 region A, 2 region B)
    result: int = 0x810
    # read only: the rows of a run after the first pass, and the runs merged
    # at a time
    run_rows: int = 0x814
    fan_in: int = 0x818


class SortJob(BaseModel):
    """One sort design: the engine's shape and the shell around it."""

    model_config = ConfigDict(frozen=True)

    name: str
    module_name: str
    # rows per sorted run after the first pass: a power of two
    run_rows: int
    # runs merged at a time: a power of two
    fan_in: int
    # the read and write beat: 128-bit quad rows, one, two or four to a beat
    data_width: Literal[128, 256, 512] = 512
    addr_width: Literal[32, 64] = 32
    # slots in the handle table. A job names three; a host that keeps other
    # tables resident needs more
    handle_table_capacity: int = 4
    # capability words the identity block advertises, computed by the caller
    operator_bitmap: int = 0x0000_0000
    host_opcode_bitmap: int = 0x0000_0000
    sort_capacity: int = 0
    build_id: int = 0
    registers: RegisterLayout = RegisterLayout()
    sort_registers: SortRegisterLayout = SortRegisterLayout()

    def model_post_init(self, _context) -> None:
        beat_rows = self.data_width // 128
        if self.run_rows < beat_rows or self.run_rows & (self.run_rows - 1):
            raise ScanCompositionError(f"run_rows must be a power of two of at least a beat of rows ({beat_rows}), got {self.run_rows}")
        if self.fan_in < 2 or self.fan_in & (self.fan_in - 1):
            raise ScanCompositionError(f"fan_in must be a power of two of at least 2, got {self.fan_in}")
        if self.handle_table_capacity < 3:
            raise ScanCompositionError(
                f"a sort job names three handles (the table and two regions); a table of {self.handle_table_capacity} cannot hold them"
            )


def generate_sort_job_top_sv(job: SortJob, *, generated_by: str = _DEFAULT_GENERATED_BY, platform_id: str) -> str:
    """The plain-Verilog top of ``job``: ``dau_sort_engine`` on a read master
    ``M_AXI_R`` and a write master ``M_AXI_W``, both ``data_width`` bits,
    behind the stream-job register window. The engine and what it
    instantiates, and ``dau_identity_registers``, are the caller's to add to
    the build."""
    platform_id_bytes = platform_id.encode("ascii")
    if not 1 <= len(platform_id_bytes) <= 4:
        raise ValueError(f"platform_id must be 1 to 4 ASCII bytes, got {platform_id!r}")
    platform_id_u32 = int.from_bytes(platform_id_bytes.ljust(4, b"\x00"), "little")
    regs, sort = job.registers, job.sort_registers
    addr_width, data_width = job.addr_width, job.data_width
    beat_bytes = data_width // 8
    wide_address = addr_width > 32
    register_names: tuple[tuple[str, int], ...] = (
        ("LAST_ERROR", regs.last_error),
        ("JOB_CONTROL", regs.job_control),
        ("JOB_STATUS", regs.job_status),
        ("INPUT_LENGTH_LOW", regs.input_length_low),
        ("RESULT_LENGTH_LOW", sort.result_length_low),
        ("HANDLE_INDEX", regs.handle_index),
        ("HANDLE_BASE_LOW", regs.handle_base_low),
        ("HANDLE_LENGTH", regs.handle_length),
        ("HANDLE_GENERATION", regs.handle_generation),
        ("HANDLE_CONTROL", regs.handle_control),
        ("JOB_HANDLE_ID", regs.job_handle_id),
        ("JOB_HANDLE_GENERATION", regs.job_handle_generation),
        ("SORT_REGION_A_HANDLE_ID", sort.region_a_handle_id),
        ("SORT_REGION_A_HANDLE_GENERATION", sort.region_a_handle_generation),
        ("SORT_REGION_B_HANDLE_ID", sort.region_b_handle_id),
        ("SORT_REGION_B_HANDLE_GENERATION", sort.region_b_handle_generation),
        ("SORT_RESULT", sort.result),
        ("SORT_RUN_ROWS", sort.run_rows),
        ("SORT_FAN_IN", sort.fan_in),
    )
    if wide_address:
        register_names = register_names + (("HANDLE_BASE_HIGH", regs.handle_base_high),)
    handle_base_write = (
        f"                    ADDR_HANDLE_BASE_LOW: handle_base[31:0] <= s_axi_wdata;\n"
        f"                    ADDR_HANDLE_BASE_HIGH: handle_base[{addr_width - 1}:32] <= s_axi_wdata[{addr_width - 33}:0];\n"
        if wide_address
        else f"                    ADDR_HANDLE_BASE_LOW: handle_base <= s_axi_wdata[{addr_width - 1}:0];\n"
    )
    handle_base_read = f"\n                    ADDR_HANDLE_BASE_HIGH: s_axi_rdata <= handle_base[{addr_width - 1}:32];" if wide_address else ""
    register_process = _axi_lite_register_process_sv(
        write_default_comment="other job fields accepted and ignored",
        reset_extra=f"""            input_length_bytes <= 32'd0;
            job_start <= 1'b0;
            handle_index <= 32'd0;
            handle_base <= {addr_width}'d0;
            handle_length <= 32'd0;
            handle_generation <= 32'd0;
            handle_install <= 1'b0;
            handle_free <= 1'b0;
            job_handle_id <= 32'd0;
            job_handle_generation <= 32'd0;
            region_a_handle_id <= 32'd0;
            region_a_handle_generation <= 32'd0;
            region_b_handle_id <= 32'd0;
            region_b_handle_generation <= 32'd0;
""",
        tick_extra="""            handle_install <= 1'b0;
            handle_free <= 1'b0;
""",
        write_cases_extra=f"""                    ADDR_INPUT_LENGTH_LOW: input_length_bytes <= s_axi_wdata;
                    ADDR_HANDLE_INDEX: handle_index <= s_axi_wdata;
{handle_base_write}                    ADDR_HANDLE_LENGTH: handle_length <= s_axi_wdata;
                    ADDR_HANDLE_GENERATION: handle_generation <= s_axi_wdata;
                    ADDR_HANDLE_CONTROL: begin
                        handle_install <= s_axi_wdata[{HANDLE_CONTROL_INSTALL_BIT}];
                        handle_free <= s_axi_wdata[{HANDLE_CONTROL_FREE_BIT}];
                    end
                    ADDR_JOB_HANDLE_ID: job_handle_id <= s_axi_wdata;
                    ADDR_JOB_HANDLE_GENERATION: job_handle_generation <= s_axi_wdata;
                    ADDR_SORT_REGION_A_HANDLE_ID: region_a_handle_id <= s_axi_wdata;
                    ADDR_SORT_REGION_A_HANDLE_GENERATION: region_a_handle_generation <= s_axi_wdata;
                    ADDR_SORT_REGION_B_HANDLE_ID: region_b_handle_id <= s_axi_wdata;
                    ADDR_SORT_REGION_B_HANDLE_GENERATION: region_b_handle_generation <= s_axi_wdata;
""",
        read_cases_extra=f"""                    ADDR_INPUT_LENGTH_LOW: s_axi_rdata <= input_length_bytes;
                    ADDR_RESULT_LENGTH_LOW: s_axi_rdata <= (job_done && !job_error) ? input_length_bytes : 32'd0;
                    ADDR_HANDLE_INDEX: s_axi_rdata <= handle_index;
                    ADDR_HANDLE_BASE_LOW: s_axi_rdata <= handle_base[31:0];{handle_base_read}
                    ADDR_HANDLE_LENGTH: s_axi_rdata <= handle_length;
                    ADDR_HANDLE_GENERATION: s_axi_rdata <= handle_generation;
                    ADDR_HANDLE_CONTROL: s_axi_rdata <= {{30'd0, handle_fail, handle_pending}};
                    ADDR_JOB_HANDLE_ID: s_axi_rdata <= job_handle_id;
                    ADDR_JOB_HANDLE_GENERATION: s_axi_rdata <= job_handle_generation;
                    ADDR_SORT_REGION_A_HANDLE_ID: s_axi_rdata <= region_a_handle_id;
                    ADDR_SORT_REGION_A_HANDLE_GENERATION: s_axi_rdata <= region_a_handle_generation;
                    ADDR_SORT_REGION_B_HANDLE_ID: s_axi_rdata <= region_b_handle_id;
                    ADDR_SORT_REGION_B_HANDLE_GENERATION: s_axi_rdata <= region_b_handle_generation;
                    ADDR_SORT_RESULT: s_axi_rdata <= {{14'd0, resolve_step, engine_passes, 7'd0, result_in_region_b}};
                    ADDR_SORT_RUN_ROWS: s_axi_rdata <= 32'd{job.run_rows};
                    ADDR_SORT_FAN_IN: s_axi_rdata <= 32'd{job.fan_in};
""",
    )
    read_ports = _m_axi_read_ports_sv(iface="M_AXI_R", prefix="m_axi_r_", addr_width=addr_width, data_width=data_width, burst_beats=_READ_BURST_BEATS)
    write_ports = _m_axi_write_ports_sv(
        iface="M_AXI_W", prefix="m_axi_w_", addr_width=addr_width, burst_beats=_WRITE_BURST_BEATS, declare_iface=True, data_width=data_width
    )
    return f"""`default_nettype none

// GENERATED by {generated_by} — do not
// edit. Sort job {job.name}: a table sorted in memory by dau_sort_engine
// (runs of {job.run_rows} rows, {job.fan_in} merged at a time) behind the DAU
// stream-job register contract. Plain-Verilog top (BD module references
// require it).
module {job.module_name} #(
    parameter [31:0] PLATFORM_ID = 32'h{platform_id_u32:08X},
    parameter [31:0] OPERATOR_BITMAP = 32'h{job.operator_bitmap:08X},
    parameter [31:0] LANE_COUNT = 32'd0,
    parameter [31:0] HOST_OPCODE_BITMAP = 32'h{job.host_opcode_bitmap:08X},
    parameter [31:0] SORT_CAPACITY = 32'd{job.sort_capacity},
    parameter [63:0] BUILD_ID = 64'h{job.build_id:016X}
) (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 s_axi_aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF S_AXI:M_AXI_R:M_AXI_W, ASSOCIATED_RESET s_axi_aresetn" *)
    input wire s_axi_aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 s_axi_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "POLARITY ACTIVE_LOW" *)
    input wire s_axi_aresetn,

{_s_axi_lite_ports_sv()}

{read_ports},
{write_ports}
);
    // window-relative decode (the AXI address carries the BAR offset)
{_register_localparams_sv(register_names)}

{_axi_lite_decode_wires_sv()}

    reg [31:0] input_length_bytes;
    reg job_start;
    reg [31:0] handle_index;
    reg [{addr_width - 1}:0] handle_base;
    reg [31:0] handle_length;
    reg [31:0] handle_generation;
    reg handle_install;
    reg handle_free;
    reg [31:0] job_handle_id;
    reg [31:0] job_handle_generation;
    reg [31:0] region_a_handle_id;
    reg [31:0] region_a_handle_generation;
    reg [31:0] region_b_handle_id;
    reg [31:0] region_b_handle_generation;

    // The job's three handles are resolved one after another, the table
    // first. Each answer comes the cycle after it is asked for, and the
    // engine starts on the third; a fault at any step ends the job with the
    // table's code and the engine is never started.
    localparam [1:0] RESOLVE_TABLE = 2'd0;
    localparam [1:0] RESOLVE_REGION_A = 2'd1;
    localparam [1:0] RESOLVE_REGION_B = 2'd2;
    reg [1:0] resolve_step;
    reg resolve_request;
    reg handle_pending;
    reg handle_fail;
    reg [7:0] handle_fail_code;
    reg [{addr_width - 1}:0] table_base;
    reg [{addr_width - 1}:0] region_a_base;
    reg [{addr_width - 1}:0] region_b_base;
    reg engine_start;
    wire handle_resolve_done;
    wire handle_resolve_fault;
    wire [7:0] handle_resolve_fault_code;
    wire [{addr_width - 1}:0] handle_resolve_base;

    // whole {_ROW_BYTES}-byte rows, and at least one
    reg length_fail;
    wire length_ok = (input_length_bytes != 32'd0) && (input_length_bytes[3:0] == 4'd0);
    // a region holds the rows rounded up to a {beat_bytes}-byte beat
    wire [31:0] region_length_bytes = (input_length_bytes + 32'd{beat_bytes - 1}) & ~32'd{beat_bytes - 1};
    wire [31:0] resolve_id = (resolve_step == RESOLVE_TABLE) ? job_handle_id
        : (resolve_step == RESOLVE_REGION_A) ? region_a_handle_id : region_b_handle_id;
    wire [31:0] resolve_generation = (resolve_step == RESOLVE_TABLE) ? job_handle_generation
        : (resolve_step == RESOLVE_REGION_A) ? region_a_handle_generation : region_b_handle_generation;
    wire [31:0] resolve_length = (resolve_step == RESOLVE_TABLE) ? input_length_bytes : region_length_bytes;

    wire engine_busy;
    wire engine_done;
    wire engine_error;
    wire [{addr_width - 1}:0] engine_result_address;
    wire [7:0] engine_passes;

    wire job_busy = handle_pending || engine_start || engine_busy;
    // the engine's done is the last job's until it takes this job's start
    wire job_done = length_fail || handle_fail || (!handle_pending && !engine_start && engine_done);
    wire result_in_region_b = engine_done && (engine_result_address == region_b_base);
    reg job_error;
    reg [7:0] job_error_code;

{_axi_lite_decode_assigns_sv()}

    always @(*) begin
        if (length_fail) begin
            job_error = 1'b1;
            job_error_code = 8'hFE;
        end else if (handle_fail) begin
            job_error = 1'b1;
            job_error_code = handle_fail_code;
        end else if (engine_error) begin
            job_error = 1'b1;
            job_error_code = 8'h{SORT_FAULT_MEMORY:02X};
        end else begin
            job_error = 1'b0;
            job_error_code = 8'd0;
        end
    end

{_identity_registers_instance_sv()}

    dau_shell_handle_table #(
        .CAPACITY({job.handle_table_capacity}),
        .INDEX_WIDTH({handle_table_index_width(job.handle_table_capacity)}),
        .ADDR_WIDTH({addr_width})
    ) handle_table (
        .clk(s_axi_aclk),
        .rst(!s_axi_aresetn),
        .program_install(handle_install),
        .program_free(handle_free),
        .program_index(handle_index),
        .program_base(handle_base),
        .program_length(handle_length),
        .program_generation(handle_generation),
        .resolve_request(resolve_request),
        .resolve_id(resolve_id),
        .resolve_generation(resolve_generation),
        .resolve_length(resolve_length),
        .resolve_done(handle_resolve_done),
        .resolve_fault(handle_resolve_fault),
        .resolve_fault_code(handle_resolve_fault_code),
        .resolve_base(handle_resolve_base)
    );

    always @(posedge s_axi_aclk) begin
        if (!s_axi_aresetn) begin
            resolve_step <= RESOLVE_TABLE;
            resolve_request <= 1'b0;
            handle_pending <= 1'b0;
            handle_fail <= 1'b0;
            handle_fail_code <= 8'd0;
            length_fail <= 1'b0;
            table_base <= {addr_width}'d0;
            region_a_base <= {addr_width}'d0;
            region_b_base <= {addr_width}'d0;
            engine_start <= 1'b0;
        end else begin
            resolve_request <= 1'b0;
            engine_start <= 1'b0;
            if (job_start) begin
                length_fail <= !length_ok;
                handle_fail <= 1'b0;
                handle_fail_code <= 8'd0;
                handle_pending <= length_ok;
                resolve_step <= RESOLVE_TABLE;
                resolve_request <= length_ok;
            end else if (handle_pending && handle_resolve_done) begin
                if (handle_resolve_fault) begin
                    handle_pending <= 1'b0;
                    handle_fail <= 1'b1;
                    handle_fail_code <= handle_resolve_fault_code;
                end else if (resolve_step == RESOLVE_TABLE) begin
                    table_base <= handle_resolve_base;
                    resolve_step <= RESOLVE_REGION_A;
                    resolve_request <= 1'b1;
                end else if (resolve_step == RESOLVE_REGION_A) begin
                    region_a_base <= handle_resolve_base;
                    resolve_step <= RESOLVE_REGION_B;
                    resolve_request <= 1'b1;
                end else begin
                    region_b_base <= handle_resolve_base;
                    handle_pending <= 1'b0;
                    engine_start <= 1'b1;
                end
            end
        end
    end

    dau_sort_engine #(
        .ADDR_WIDTH({addr_width}),
        .DATA_WIDTH({data_width}),
        .CAPACITY({job.run_rows}),
        .FAN_IN({job.fan_in})
    ) engine (
        .clk(s_axi_aclk),
        .rst(!s_axi_aresetn),
        .start(engine_start),
        .table_address(table_base),
        .row_count({{4'd0, input_length_bytes[31:4]}}),
        .region_a_address(region_a_base),
        .region_b_address(region_b_base),
        .busy(engine_busy),
        .done(engine_done),
        .error(engine_error),
        .result_address(engine_result_address),
        .passes(engine_passes),
        .m_axi_araddr(m_axi_r_araddr),
        .m_axi_arlen(m_axi_r_arlen),
        .m_axi_arsize(m_axi_r_arsize),
        .m_axi_arburst(m_axi_r_arburst),
        .m_axi_arvalid(m_axi_r_arvalid),
        .m_axi_arready(m_axi_r_arready),
        .m_axi_rdata(m_axi_r_rdata),
        .m_axi_rresp(m_axi_r_rresp),
        .m_axi_rlast(m_axi_r_rlast),
        .m_axi_rvalid(m_axi_r_rvalid),
        .m_axi_rready(m_axi_r_rready),
        .m_axi_awaddr(m_axi_w_awaddr),
        .m_axi_awlen(m_axi_w_awlen),
        .m_axi_awsize(m_axi_w_awsize),
        .m_axi_awburst(m_axi_w_awburst),
        .m_axi_awvalid(m_axi_w_awvalid),
        .m_axi_awready(m_axi_w_awready),
        .m_axi_wdata(m_axi_w_wdata),
        .m_axi_wstrb(m_axi_w_wstrb),
        .m_axi_wlast(m_axi_w_wlast),
        .m_axi_wvalid(m_axi_w_wvalid),
        .m_axi_wready(m_axi_w_wready),
        .m_axi_bresp(m_axi_w_bresp),
        .m_axi_bvalid(m_axi_w_bvalid),
        .m_axi_bready(m_axi_w_bready)
    );

{register_process}
endmodule

{generate_shell_handle_table_v(capacity=job.handle_table_capacity, addr_width=addr_width, generated_by=generated_by)}
`default_nettype wire
"""
