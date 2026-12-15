// SPDX-License-Identifier: GPL-3.0-only
// FPGA-only firmware execution, explicit diagnostic checkpoint resume.
module emu (
`include "sys/emu_ports.vh"
);
localparam TTX_CONF=
`ifdef PACE_TELETEXT_LIVE
"O8,Live Teletext,On,Off;";
`else
"";
`endif

localparam CONF_STR={"Pace2500N_TS;;",
                     "F0,BIN,Load FLASH_U202.bin;",
							"F1,BIN,Load RAM checkpoint;",
							"F2,BIN,Load CPU state;",
							"F3,TS,Load transport stream (64MiB max);",
							"S0,TS,Stream transport stream / live ring;",
							"S1,BIN,EEPROM save (64 KiB);",
							"O6,Widescreen on 4:3,Stretch,Letterbox;",
							"O3,Display,Guide,Diagnostics;",
							"O4,Diagnostic RF lock,From TS,Off;",
							"O5,Broadcast clock (TOT),MiSTer RTC,TS file;",
							"O7,Boot,Cold from flash,Checkpoint;",
							TTX_CONF,
							"O9,IR remote (USER_IO),On,Off;",
							"-;",
							"R0,Reset (reload checkpoint);",
							"V,0.8.0B (live Teletext / 888)"};
							
wire clk_sys,clk_video,clk_mem,clk_dec,clk_dot,pll_locked;
wire clk_cpu2x,clk_cpu1x;
pll pll(.refclk(CLK_50M),.rst(1'b0),.outclk_0(clk_sys),.outclk_1(clk_video),
 .outclk_2(clk_mem),.outclk_3(clk_dec),.outclk_4(clk_dot),.outclk_5(clk_cpu2x),.outclk_6(clk_cpu1x),.locked(pll_locked));
// Unused platform interfaces: MiSTer sys_top remains responsible for
// pinout, HPS bus, and video/composite sync on the analogue board.
assign ADC_BUS='Z;
assign USER_OUT='1;
assign {UART_RTS,UART_DTR}=2'b00;
assign {SD_SCK,SD_MOSI,SD_CS}='Z;
assign {SDRAM_DQ,SDRAM_A,SDRAM_BA,SDRAM_CLK,SDRAM_CKE,
        SDRAM_DQML,SDRAM_DQMH,SDRAM_nWE,SDRAM_nCAS,
        SDRAM_nRAS,SDRAM_nCS}='Z;
`ifdef MISTER_DUAL_SDRAM
assign {SDRAM2_DQ,SDRAM2_A,SDRAM2_BA,SDRAM2_CLK,SDRAM2_nRAS,
        SDRAM2_nCAS,SDRAM2_nWE,SDRAM2_nCS}='Z;
`endif
`ifdef MISTER_FB
assign FB_EN=1'b0;
assign FB_FORMAT=5'd0;
assign FB_WIDTH=12'd0;
assign FB_HEIGHT=12'd0;
assign FB_BASE=32'd0;
assign FB_STRIDE=14'd0;
assign FB_FORCE_BLANK=1'b0;
`ifdef MISTER_FB_PALETTE
assign {FB_PAL_CLK,FB_PAL_ADDR,FB_PAL_DOUT,FB_PAL_WR}='0;
`endif
`endif
assign VGA_SL=2'b00;
assign VGA_SCALER=1'b0;
assign VGA_DISABLE=1'b0;
assign HDMI_FREEZE=1'b0;
assign HDMI_BLACKOUT=1'b0;
assign HDMI_BOB_DEINT=1'b1; // Interlaced field bob for HDMI fallback
assign LED_POWER=2'b00;
assign LED_DISK=2'b00;

assign AUDIO_MIX=2'b00;
assign VIDEO_ARX=13'd4;
assign VIDEO_ARY=13'd3;
assign BUTTONS=2'b00;
assign DDRAM_CLK=clk_sys;

wire [1:0] buttons;
// Streamed transport stream: image slot 0 (MGL type "s"), read ahead into a
// DDR3 ring and played at the broadcast rate; any length, looped.
wire img_mounted,sd_ack,sd_buff_wr,sd_rd,sd_wr;wire [15:0] sd_buff_din;wire [63:0] img_size;wire [31:0] sd_lba;wire [5:0] sd_blk_cnt;
// Image slot 1: the box's EEPROM save file (rtl/pace_eeprom_save.sv).
wire [1:0] img_mounts,sd_acks;
wire ee_sd_rd,ee_sd_wr;wire [15:0] ee_sd_din;wire [31:0] ee_sd_lba;wire [5:0] ee_sd_blk_cnt;
assign img_mounted=img_mounts[0];assign sd_ack=sd_acks[0];
wire [12:0] sd_buff_addr;wire [15:0] sd_buff_dout;
wire [127:0] status;
wire [10:0] ps2_key;
wire [64:0] rtc;
wire ioctl_download,ioctl_wr;
wire [15:0] ioctl_index,ioctl_dout;
wire [26:0] ioctl_addr;
wire ioctl_wait;
hps_io #(.CONF_STR(CONF_STR),.WIDE(1),.VDNUM(2)) io (
 .clk_sys(clk_sys),.HPS_BUS(HPS_BUS),.buttons(buttons),.status(status),.status_in(status),
 .status_set(1'b0),.status_menumask(16'h0000),.ps2_key(ps2_key),.RTC(rtc),
 .video_rotated(1'b0),.new_vmode(1'b0),
 .ioctl_download(ioctl_download),.ioctl_wr(ioctl_wr),.ioctl_index(ioctl_index),
 .ioctl_addr(ioctl_addr),.ioctl_dout(ioctl_dout),.ioctl_wait(ioctl_wait),
 .ioctl_upload_req(1'b0),.ioctl_upload_index(8'h00),.ioctl_din(16'h0000),
 .img_mounted(img_mounts),.img_readonly(),.img_size(img_size),
 .sd_lba('{sd_lba,ee_sd_lba}),.sd_blk_cnt('{sd_blk_cnt,ee_sd_blk_cnt}),.sd_rd({ee_sd_rd,sd_rd}),.sd_wr({ee_sd_wr,sd_wr}),.sd_ack(sd_acks),
 .sd_buff_addr(sd_buff_addr),.sd_buff_dout(sd_buff_dout),.sd_buff_din('{sd_buff_din,ee_sd_din}),.sd_buff_wr(sd_buff_wr));
wire core_reset=!pll_locked || RESET || buttons[1] || status[0];
`ifdef PACE_TELETEXT_TEST
// F11 is a lab-only output test; never sends a firmware remote command.
reg ttx_trigger=0,ttx_key_old=0;
(* async_reg="true" *) reg [31:0] ttx_meta=0,ttx_status=0;
assign PACE_TTX_TRIGGER=ttx_trigger;
always @(posedge clk_sys)begin
 ttx_meta<=PACE_TTX_STATUS;ttx_status<=ttx_meta;
 ttx_key_old<=ps2_key[10];
 if(core_reset)begin ttx_trigger<=0;ttx_key_old<=ps2_key[10];end
 else if(ps2_key[10]!=ttx_key_old && ps2_key[9] && ps2_key[8:0]==9'h078)
  ttx_trigger<=!ttx_trigger;
end
`endif
// Cold boot (OSD "Boot: Cold from flash", the default on this branch): the CPU starts at the reset vector with no RAM/CPU
// checkpoint, as a powered-on box does. The front-panel controller resets the CPU when the
// firmware sends it command 0x12 (the loader's handoff to the application: it stores the chosen
// image's header in RAM, sends 0x12 and sleeps; on the next boot it finds the header and jumps -
// re/APPLICATION_HANDOFF_INVESTIGATION.md). soc_reset is that reset: the CPU and the chip's
// own blocks, never the external RAM, the EEPROM, the loaded files or the incoming stream.
wire cold_boot=!status[7];
wire fp_reset_request;
reg [7:0] warm_count=0;
always @(posedge clk_sys)
 if(core_reset)warm_count<=0;
 else if(fp_reset_request && cold_boot)warm_count<=8'd255;
 else if(warm_count!=0)warm_count<=warm_count-1'b1;
wire soc_reset=core_reset || warm_count!=0;
reg loaded_flash=0,loaded_ram=0,loaded_state=0;
reg previous_download=0;reg [15:0] last_download_index=0;
reg [26:0] last_download_address=0;
reg [15:0] state_high=0;
wire loaded_stream;wire [26:0] stream_length;
// stream_restart: playback starts again (new file, or a new live session at a
// packet boundary). stream_resync additionally resynchronises the demux's
// packet framing (new mount, or a live switch forced while stalled mid-packet).
wire stream_restart,stream_resync,streaming,stream_live;
wire stream_loading=(ioctl_download && ioctl_index==3) || stream_resync;
pace_ts_load_tracker stream_file(.clk(clk_sys),.reset(core_reset),.download(stream_loading),
 .wr(ioctl_wr && stream_loading),.address(ioctl_addr),.loaded(loaded_stream),.length(stream_length));
wire ee_loading;
wire [15:0] ee_b_addr,ee_a_addr;wire ee_b_we,ee_a_we;wire [7:0] ee_b_wdata,ee_b_q;
wire ee_mounted;wire [15:0] ee_saved_blocks;
// Power-on (cold boot): SDRAM does not keep its contents without power, so the guest RAM is
// cleared before the CPU starts; otherwise an earlier session's RAM - the loader's "warm boot"
// signature and handoff header included - would look like a warm reset to the loader.
// (The clear's state machine is with the DDR arbiter below.)
reg ram_clearing=0,ram_cleared=0;reg [20:0] clear_index=0;
reg clear_we=0;
wire clear_store=clear_we;
wire holding=ioctl_download || !loaded_flash || (cold_boot ? !ram_cleared : (!loaded_ram || !loaded_state)) || ee_loading;
wire state_write=ioctl_download && ioctl_wr && ioctl_index==2 && ioctl_addr[1];
wire [31:0] state_data={state_high,ioctl_dout[7:0],ioctl_dout[15:8]};
always @(posedge clk_sys)begin
 previous_download<=ioctl_download;
 if(core_reset)begin
  loaded_flash<=0;loaded_ram<=0;loaded_state<=0;
 end
 else begin
  if(ioctl_download && ioctl_wr)begin
   last_download_index<=ioctl_index;last_download_address<=ioctl_addr;
   if(ioctl_index==2 && !ioctl_addr[1])state_high<={ioctl_dout[7:0],ioctl_dout[15:8]};
  end
  if(previous_download && !ioctl_download)case(last_download_index)
   0:loaded_flash<=last_download_address>=2097150;
   1:loaded_ram<=last_download_address>=16777214;
   2:loaded_state<=last_download_address>=274;
   default:begin end
  endcase
 end
end

wire key_valid,key_pressed;wire [7:0] key_code,last_key;
wire [31:0] key_count;
pace_keyboard_remote keyboard(.clk(clk_sys),.reset(core_reset),.ps2_key(ps2_key),
 .event_valid(key_valid),.event_pressed(key_pressed),.remote_code(key_code),.event_count(key_count));
// Real Sky / Sky+ / Sky+ HD handset: a demodulating IR receiver (active-low
// output) on ANY USER_IO pin. The pins idle high (weak pull-ups, USER_OUT all
// released), so their AND is the receiver output whichever pin it is on.
// OSD "IR remote" Off ignores the port (e.g. a SNAC controller is plugged in).
wire ir_valid,ir_pressed;wire [7:0] ir_code;wire [31:0] ir_frames;wire [19:0] ir_last_frame;
pace_ir_remote #(.CLK_HZ(50000000)) ir_remote(.clk(clk_sys),.reset(core_reset),.enable(!status[9]),.ir_n(&USER_IN),
 .event_valid(ir_valid),.event_pressed(ir_pressed),.remote_code(ir_code),
 .frame_count(ir_frames),.last_frame(ir_last_frame));
// Keyboard and handset share the firmware's remote-key path. Handset events
// wait one clock, and yield to a keyboard event in the same cycle.
reg ir_wait=0,ir_wait_pressed=0;reg [7:0] ir_wait_code=0;
always @(posedge clk_sys)
 if(core_reset)ir_wait<=0;
 else if(ir_valid)begin ir_wait<=1;ir_wait_pressed<=ir_pressed;ir_wait_code<=ir_code;end
 else if(!key_valid)ir_wait<=0;
wire remote_valid=key_valid || ir_wait;
wire remote_pressed=key_valid ? key_pressed : ir_wait_pressed;
wire [7:0] remote_code=key_valid ? key_code : ir_wait_code;
wire cq,cw,ca,cv,gq,gw,ga,gv,vq,va,vv,tq,ta,tv,dq,da;
wire [28:0] cad,gad,vad,tad,dad;
wire [63:0] cwd,gwd,dwd;wire [7:0] cbe,gbe,dbe;
wire iq,iw,irdy,irq,prdy,device_req,device_ready;wire [31:0] ia,id,ir,pir,dir;wire [1:0] iz;
// EMMA MPEG decoder interrupt status / header registers (driven by the decoder)
wire mpeg_hit,mpeg_irq;wire [31:0] mpeg_rdata;
wire image_hit;wire [31:0] image_rdata;
wire dec_seq_evt,dec_gop_evt,dec_pic_evt,dec_field_evt,dec_end_evt;wire [11:0] dec_seq_h,dec_seq_v;wire [3:0] dec_seq_ar;
wire [22:0] dec_gop_tc;wire [1:0] dec_pic_ps;
wire demux_selected=ia[31:12]==20'hb000a;
wire demux_config_ready;
assign device_ready=demux_selected?device_req && demux_config_ready:image_hit?device_req:prdy;
pace_mmio_response mmio_bus(.clk(clk_sys),.reset(soc_reset),.hold(holding),.cpu_req(iq),
 .cpu_ready(irdy),.cpu_data(ir),.device_req(device_req),.device_ready(device_ready),.device_data(demux_selected?dir:image_hit?image_rdata:mpeg_hit?mpeg_rdata:pir));
wire ts_valid,ts_ready,demux_irq;wire [7:0] ts_data;
`ifdef PACE_TELETEXT_LIVE
reg [3:0] ttx_flush=15;
reg ttx_window_old=0;
always @(posedge clk_sys)begin
 ttx_window_old<=ttx_status[28];
 if(core_reset || (ttx_window_old && !ttx_status[28]) ||
    (ps2_key[10]!=ttx_key_old && ps2_key[9] && ps2_key[8:0]==9'h078))ttx_flush<=15;
 else if(ttx_flush!=0)ttx_flush<=ttx_flush-1'b1;
end
assign PACE_TTX_CLK=clk_sys;
assign PACE_TTX_RESET=core_reset || stream_loading || stream_restart || ttx_flush!=0 || status[8] || ttx_status[28];
assign PACE_TTX_ENABLE=!status[8];
pace_teletext_pes text_transport(.clk(clk_sys),.reset(PACE_TTX_RESET),
 .strobe(ts_valid && ts_ready),.packet_start(ts_boundary),.data(ts_data),.space(PACE_TTX_SPACE),
 .valid(PACE_TTX_WR),.value(PACE_TTX_DATA),.accepted(),.dropped());
`endif
wire [15:0] av_video,av_audio;
wire raw_valid,raw_ready;wire [7:0] raw_data;wire [31:0] tot_rewrites;
wire [31:0] ts_loops,ts_packets,ts_sections,ts_dropped,ts_crc_errors;
wire [31:0] pc,inst,retired,ram_writes,last_ram,mmio_address,mmio_value,mmio_read,mmio_writes,guessed_reads,interrupt_count;
wire [7:0] cpu_halt,model_halt,gpu_error,video_error;
wire mips16;
wire gpu_start,gpu_done,gpu_busy;wire [7:0] gburst;
wire [31:0] gpu_descriptor,osd_root,gpu_count,gpu_last,serial_frames,key_frames,timer_acks,gpu_acks,video_frames,video_underruns;
wire [7:0] halt_code=cpu_halt!=0?cpu_halt:model_halt!=0?model_halt:gpu_error!=0?gpu_error:video_error!=0?video_error:capture_error;
// The CPU: pipelined, cached NEC VR4110 (rtl/pace_r4k.sv, rtl/r4k), 67.5 MHz core. It reads the
// whole flash (boot block included) from DDR through its caches, as the real one reads U202.
wire trace_next,trace_frozen;wire [511:0] trace_page_data;
wire [31:0] dbg_fetch_stall,dbg_cached_stall,dbg_mem_stall,dbg_exceptions,dbg_cause,dbg_epc,dbg_badvaddr;
wire [5:0] cpu_errors;wire [31:0] cpu_unmapped;wire [7:0] cburst;
pace_r4k #(.COUNT_NUM(3),.COUNT_DEN(10),.TRACE_PC(32'h800519aa),.TRACE_STACKFAULT(1)) cpu(.clk_sys(clk_sys),.clk1x(clk_cpu1x),.clk2x(clk_cpu2x),
 .reset_sys(soc_reset),.trace_reset(core_reset),.hold_sys(holding),.ckpt_loaded(loaded_state && !cold_boot),
 .state_wr(state_write),.state_index(ioctl_addr[8:2]),.state_data(state_data),.io_irq(irq),
 .ddr_req(cq),.ddr_we(cw),.ddr_addr(cad),.ddr_wdata(cwd),.ddr_be(cbe),.ddr_burst(cburst),
 .ddr_accept(ca),.ddr_rvalid(cv),.ddr_rdata(DDRAM_DOUT),
 .io_req(iq),.io_we(iw),.io_addr(ia),.io_wdata(id),.io_size(iz),.io_rdata(ir),.io_ready(irdy),
 .pc(pc),.retired(retired),.errors(cpu_errors),.unmapped(cpu_unmapped),
 .dbg_fetch_stall(dbg_fetch_stall),.dbg_cached_stall(dbg_cached_stall),.dbg_mem_stall(dbg_mem_stall),
 .dbg_exceptions(dbg_exceptions),.dbg_cause(dbg_cause),.dbg_epc(dbg_epc),.dbg_badvaddr(dbg_badvaddr),
 .trace_next(trace_next),.trace_page_data(trace_page_data),
 // the trace freezes on the firmware's TLB-refill panic path (rtl/pace_r4k.sv) and on any
 // model halt or CPU error (diagnostics: the instructions that led to it)
 .trace_trigger(model_halt!=0 || cpu_errors!=0 || capture_error!=0),.trace_frozen(trace_frozen));
// Telemetry: IR= the CPU's error flags, RAM= accesses outside the memory map, IRQ= exception
// entries. (CPU error flags are not shown as a halt: halt_code switches the screen to
// diagnostics.) PROF lines carry the panic trace (rtl/pace_r4k.sv) once it has frozen.
assign cpu_halt=8'd0;assign inst={26'd0,cpu_errors};assign ram_writes=cpu_unmapped;

assign guessed_reads=0;assign interrupt_count=dbg_exceptions;assign mips16=pc[0];
wire lsi_bus;   // diagnostics (UART trace)
wire [31:0] fp_debug;
pace_guide_peripherals #(.CAPTURE_DMA(1)) devices(.clk(clk_sys),.reset(soc_reset),.hold(holding),.retired(retired),
 .io_req(device_req && !demux_selected && !image_hit),.io_we(iw),.io_addr(ia),.io_wdata(id),.io_size(iz),.io_rdata(pir),.io_ready(prdy),.io_irq(irq),
 .key_valid(remote_valid),.key_pressed(remote_pressed),.key_code(remote_code),.gpu_start(gpu_start),
 .gpu_descriptor(gpu_descriptor),.osd_root(osd_root),.gpu_done(gpu_done),.transport_irq(demux_irq),.mpeg_irq(mpeg_irq),
 // tuner lock: a transport is arriving (loaded file, or a streamed/live image)
 .transport_lock((loaded_stream || streaming) && ts_packets>=3 && !status[4]),.model_halt(model_halt),
 .serial_frames(serial_frames),.key_frames(key_frames),.timer_acks(timer_acks),.gpu_acks(gpu_acks),.last_key(last_key),
 .ee_b_addr(ee_b_addr),.ee_b_we(ee_b_we),.ee_b_wdata(ee_b_wdata),.ee_b_q(ee_b_q),.ee_a_we(ee_a_we),.ee_a_addr(ee_a_addr),
 .cold(cold_boot),.fp_reset_request(fp_reset_request),.lsi_bus(lsi_bus),.fp_debug(fp_debug),
 .dma5_start(dma5_start),.dma5_stop(dma5_stop),.dma5_descriptor(dma5_descriptor),.dma5_done(dma5_done),
 .dma7_start(dma7_start),.dma7_stop(dma7_stop),.dma7_descriptor(dma7_descriptor),.dma7_done(dma7_done));
// EMMA memory-to-transport DMA (channel 5): the loader's demux self-test copies transport
// packets from flash into the demux through it; the application feeds the Guide backdrop's
// MPEG video ES to the decoder through it (dma_video_es, rtl/pace_section_demux.sv).
wire dma_video_es,demux_dma_ready;
wire dma5_start,dma5_stop,dma5_done,dma5_busy,dma5_valid,dma5_ready;wire [31:0] dma5_descriptor;wire [7:0] dma5_data;
wire xq,xa,xv;wire [28:0] xad;
pace_transport_dma transport_dma(.clk(clk_sys),.reset(soc_reset),.hold(holding),
 .start(dma5_start),.stop(dma5_stop),.descriptor(dma5_descriptor),.done(dma5_done),.busy(dma5_busy),
 .mem_req(xq),.mem_addr(xad),.mem_accept(xa),.mem_rvalid(xv),.mem_rdata(DDRAM_DOUT),
 .out_valid(dma5_valid),.out_ready(dma5_ready),.out_data(dma5_data));
// DMA7 copies the decoder's completed PAL picture into the firmware's own
// still-image buffers. All completion IRQs originate from accepted pixel writes.
wire dma7_start,dma7_stop,dma7_done,capture_busy,capture_valid;
wire [31:0] dma7_descriptor;wire [7:0] capture_error,capture_mb_width;
wire [1:0] capture_frame;
wire hq,hw,ha,hv;wire [28:0] had;wire [63:0] hwd;wire [7:0] hbe;
pace_video_capture_dma capture_dma(.clk(clk_sys),.reset(soc_reset),.hold(holding),
 .start(dma7_start),.stop(dma7_stop),.descriptor(dma7_descriptor),
 .io_write(device_req && device_ready && iw && !holding && !demux_selected),.io_addr(ia),.io_wdata(id),
 .field_tick(dec_field_evt),.frame_valid(capture_valid),.frame_id(capture_frame),
 .frame_mb_width(capture_mb_width),.frame_width(dec_seq_h),.frame_height(dec_seq_v),
 .busy(capture_busy),.done(dma7_done),.error(capture_error),
 .mem_req(hq),.mem_write(hw),.mem_addr(had),.mem_wdata(hwd),.mem_be(hbe),
 .mem_accept(ha),.mem_rvalid(hv),.mem_rdata(DDRAM_DOUT));
// The EEPROM survives a power cycle: kept in the slot-1 save file. Reset only by the PLL, so
// a core reset (checkpoint reload) keeps the mount.
pace_eeprom_save eeprom_save(.clk(clk_sys),.reset(!pll_locked),
 .img_mounted(img_mounts[1]),.img_size(img_size),
 .sd_lba(ee_sd_lba),.sd_blk_cnt(ee_sd_blk_cnt),.sd_rd(ee_sd_rd),.sd_wr(ee_sd_wr),.sd_ack(sd_acks[1]),
 .sd_buff_addr(sd_buff_addr),.sd_buff_dout(sd_buff_dout),.sd_buff_wr(sd_buff_wr),.sd_buff_din(ee_sd_din),
 .ee_addr(ee_b_addr),.ee_we(ee_b_we),.ee_wdata(ee_b_wdata),.ee_q(ee_b_q),
 .ee_commit_we(ee_a_we),.ee_commit_addr(ee_a_addr),
 .loading(ee_loading),.mounted(ee_mounted),.saved_blocks(ee_saved_blocks));
pace_guide_blitter gpu(.clk(clk_sys),.reset(soc_reset),.hold(holding),.start(gpu_start),.descriptor(gpu_descriptor),
 .done(gpu_done),.busy(gpu_busy),.error(gpu_error),.completions(gpu_count),.last_opcode(gpu_last),
 .mem_req(gq),.mem_we(gw),.mem_addr(gad),.mem_wdata(gwd),.mem_be(gbe),.mem_burst(gburst),
 .mem_accept(ga),.mem_rvalid(gv),.mem_rdata(DDRAM_DOUT));

wire [31:0] stream_written,stream_played,stream_loops,stream_underruns;
wire epg_mode,epg_music;
wire sq,sa;wire [28:0] sad;wire [63:0] swd;wire [7:0] sbe;
wire [16:0] utc_seconds;wire utc_valid;wire [39:0] stream_start;
pace_ts_stream ts_stream(.clk(clk_sys),.reset(core_reset),.now_seconds(utc_seconds),.now_valid(utc_valid),
 .img_mounted(img_mounted),.img_size(img_size),
 .sd_lba(sd_lba),.sd_blk_cnt(sd_blk_cnt),.sd_rd(sd_rd),.sd_wr(sd_wr),.sd_ack(sd_ack),
 .sd_buff_addr(sd_buff_addr),.sd_buff_dout(sd_buff_dout),.sd_buff_wr(sd_buff_wr),.sd_buff_din(sd_buff_din),
 .video_pid(av_video),.audio_pid(av_audio),.underruns(stream_underruns),.letterbox(status[6]),.boundary(ts_boundary),
 .resync(stream_resync),.live(stream_live),.epg_mode(epg_mode),.epg_music(epg_music),
 .played(stream_played),.active(streaming),.restart(stream_restart),.written(stream_written),.loops(stream_loops),.start_byte(stream_start),
 .mem_req(sq),.mem_addr(sad),.mem_wdata(swd),.mem_be(sbe),.mem_accept(sa));
// Pre-fill 512 KiB of the ring (0.67 s) before playing a stream, so network
// latency on the share does not starve the player.
reg stream_go=0;
always @(posedge clk_sys)if(core_reset || stream_restart)stream_go<=0;else if(stream_written>=32'd524288 || stream_loops!=0)stream_go<=1;
// Packet phase of the replayed stream (for live switches between packets).
reg [7:0] ts_phase=0;
wire ts_boundary=ts_phase==0;
always @(posedge clk_sys)
 if(core_reset || stream_loading || stream_restart)ts_phase<=0;
 else if(raw_valid && raw_ready)ts_phase<=ts_phase==8'd187 ? 8'd0 : ts_phase+1'b1;
pace_ts_replay transport(.clk(clk_sys),.reset(core_reset || stream_loading || stream_restart),.hold(holding),
 .enabled((streaming && stream_go) || (!streaming && loaded_stream)),.length(streaming ? 27'h400000 : stream_length),
 .fast(streaming || stream_length>27'd1048576),.stream(streaming),.available(stream_written),
 .played(stream_played),.underruns(stream_underruns),.valid(raw_valid),.ready(raw_ready),.data(raw_data),.loops(ts_loops),
 .mem_req(tq),.mem_addr(tad),.mem_accept(ta),.mem_rvalid(tv),.mem_rdata(DDRAM_DOUT));
// The replayed broadcast's TOT carries today's date/time from the MiSTer RTC.
pace_tot_clock broadcast_clock(.clk(clk_sys),.reset(core_reset || stream_loading || stream_restart),.enable(!status[5]),.rtc(rtc),
 .in_valid(raw_valid),.in_ready(raw_ready),.in_data(raw_data),.out_valid(ts_valid),.out_ready(ts_ready),.out_data(ts_data),.rewritten(tot_rewrites),
 .seconds_of_day(utc_seconds),.time_valid(utc_valid));
pace_section_demux demux(.clk(clk_sys),.reset(soc_reset),.stream_reset(stream_loading),.hold(holding),
 .ts_valid(ts_valid),.ts_ready(ts_ready),.ts_data(ts_data),
 .dma_valid(dma5_valid && !dma_video_es),.dma_busy(dma5_busy && !dma_video_es),.dma_ready(demux_dma_ready),.dma_data(dma5_data),
 .dma_video_es(dma_video_es),.cold(cold_boot),
 .io_req(device_req && demux_selected),.io_we(iw),.io_addr(ia),.io_wdata(id),.io_size(iz),.io_rdata(dir),.irq(demux_irq),.config_ready(demux_config_ready),
 .mem_req(dq),.mem_addr(dad),.mem_wdata(dwd),.mem_be(dbe),.mem_accept(da),
 .packets(ts_packets),.sections(ts_sections),.dropped(ts_dropped),.crc_errors(ts_crc_errors),
 .av_video(av_video),.av_audio(av_audio),.av_pcr());

// ---- MPEG A/V: the elementary streams on the PIDs the firmware routes to the
// EMMA's A/V decoder (B000A094 video, B000A098 audio, bit 14 = on).
// (av_video/av_audio are declared with the transport wiring above)
wire video_on=av_video[14] && !epg_mode && !holding;
// Keep the home service on the decoder throughout the firmware's EPG mode.
// Before the home service arrives (or when it has no music), mute TV audio.
wire [12:0] audio_route=epg_mode ? 13'h0288 : av_audio[12:0];
wire audio_on=(epg_mode ? epg_music : av_audio[14]) && !holding;
reg [12:0] previous_audio_route=13'h1fff;
always @(posedge clk_sys)previous_audio_route<=audio_route;
wire audio_reset=soc_reset || stream_loading || stream_restart || !audio_on ||
                 previous_audio_route!=audio_route;
wire [7:0] ves_data,aes_data;wire ves_valid,ves_ready,aes_valid,aes_full;
wire still_q,still_a,still_v;
wire [28:0] still_addr;
wire [7:0] still_data;
wire still_valid,still_present,decoder_ready;
// Host-injected Guide backdrop: checkpoint boot only. A cold-booted firmware sends the
// backdrop itself, through DMA channel 5 (es_dma below).
wire still_enable=epg_mode && !holding && !cold_boot;
wire es_dma=dma_video_es && !holding;
wire es_memory=still_enable || es_dma;   // decoder fed from memory instead of the broadcast
reg es_memory_q=0;
reg guide_picture_held=0;
reg [7:0] flush_count=0;
wire live_video_requested=video_on && av_video[12:0]!=13'h1fff;
// A new video PID (channel change with video left enabled) or a new stream
// flushes the decoder too, so mpeg2 vld.v's post-flush re-align drops pictures
// until an I-frame (and the leading B-frames after it) instead of predicting
// the new channel from the old channel's reference frames. Not while the
// decoder is fed from memory (Guide backdrop / firmware DMA picture).
reg [12:0] previous_video_pid=13'h1fff;
always @(posedge clk_sys)previous_video_pid<=av_video[12:0];
wire video_retune=!es_memory &&
                  ((video_on && previous_video_pid!=av_video[12:0]) || stream_restart || stream_loading);
wire decoder_handover=es_memory!=es_memory_q || (guide_picture_held && live_video_requested) || video_retune;
wire decoder_flush=decoder_handover || flush_count!=0;
// Request for the video plane blank (below): a broadcast retune, or the
// firmware switching video back on (it may clear bit 14 while it zaps, which
// flushes the decoder through `enable`). Stretched to 256 clk_sys cycles so
// clk_video always sees it. Not for the Guide/memory handovers, whose single
// picture must stay visible.
reg video_on_q=0;reg [7:0] retune_req=0;
always @(posedge clk_sys)begin
 video_on_q<=video_on;
 if(core_reset)retune_req<=0;
 else if(video_retune || (video_on && !video_on_q && !es_memory))retune_req<=8'd255;
 else if(retune_req!=0)retune_req<=retune_req-1'b1;
end
wire retune_flush=retune_req!=0;
always @(posedge clk_sys)begin
 // A successful native DMA7 proves this is the firmware's decoded picture.
 // Its display survives closing the memory input; a real TV video route or
 // a new memory picture releases it. No host backdrop is used in cold mode.
 if(soc_reset || (es_memory && !es_memory_q) || live_video_requested)guide_picture_held<=0;
 else if(dma7_done && es_dma)guide_picture_held<=1;
end
always @(posedge clk_sys)begin
 es_memory_q<=es_memory;
 if(core_reset)flush_count<=0;
 else if(decoder_handover)flush_count<=8'd255;
 else if(flush_count!=0)flush_count<=flush_count-1'b1;
end
// (Checkpoint boot: the host-injected backdrop owns the decoder, so a firmware ES transfer is
// taken and dropped there, as it was when it went into the demux.)
assign dma5_ready=dma_video_es ? !holding && (still_enable || (decoder_ready && !decoder_flush)) : demux_dma_ready;
pace_guide_still guide_still(.clk(clk_sys),.reset(soc_reset),.enable(still_enable),
 .mem_req(still_q),.mem_addr(still_addr),.mem_accept(still_a),.mem_rvalid(still_v),.mem_rdata(DDRAM_DOUT),
 .data(still_data),.valid(still_valid),.ready(decoder_ready && !decoder_flush),.present(still_present));
assign ves_ready=decoder_ready && !es_memory && !decoder_flush;
wire [31:0] ves_bytes,aes_bytes;wire [15:0] ves_dropped,aes_dropped;
pace_av_pes #(.FIFO_BITS(10)) av_pes(.clk(clk_sys),.reset(soc_reset || stream_loading || stream_restart),.ts_strobe(ts_valid && ts_ready),.ts_data(ts_data),
 .video_pid(av_video[12:0]),.audio_pid(audio_route),.video_on(video_on),.audio_on(audio_on && !audio_reset),
 .video_data(ves_data),.video_valid(ves_valid),.video_ready(ves_ready),
 .audio_data(aes_data),.audio_valid(aes_valid),.audio_ready(!aes_full),
 .video_bytes(ves_bytes),.audio_bytes(aes_bytes),.video_dropped(ves_dropped),.audio_dropped(aes_dropped));
wire [7:0] dec_r,dec_g,dec_b;wire dec_en,dec_hs,dec_vs;wire [11:0] dec_h,dec_v;
wire dec_live,dec_busy;wire [15:0] dec_pictures,dec_pickups,dec_late;wire [7:0] dec_vbuf;wire [13:0] dec_hsize,dec_vsize;
wire [31:0] decoder_memory_debug;
pace_mpeg_video mpeg_video(.clk_sys(clk_sys),.clk_dec(clk_dec),.clk_mem(clk_mem),.clk_dot(clk_dot),
 .reset(!pll_locked || RESET),.flush(decoder_flush),.enable(video_on || es_memory),.still(es_memory),
 .capture_hold(capture_busy),.capture_valid(capture_valid),.capture_frame(capture_frame),.capture_mb_width(capture_mb_width),
 .keep_picture(guide_picture_held),.memory_debug(decoder_memory_debug),
 .es_data(still_enable ? still_data : es_dma ? dma5_data : ves_data),
 .es_valid(!decoder_flush && (still_enable ? still_valid : es_dma ? dma5_valid : ves_valid)),.es_ready(decoder_ready),
 .ddr_addr(DDRAM2_ADDR),.ddr_burstcnt(DDRAM2_BURSTCNT),.ddr_read(DDRAM2_RD),.ddr_write(DDRAM2_WE),
 .ddr_wdata(DDRAM2_DIN),.ddr_be(DDRAM2_BE),.ddr_rdata(DDRAM2_DOUT),.ddr_rvalid(DDRAM2_DOUT_READY),.ddr_waitrequest(DDRAM2_BUSY),
 .r(dec_r),.g(dec_g),.b(dec_b),.pixel_en(dec_en),.hs(dec_hs),.vs(dec_vs),.h_pos(dec_h),.v_pos(dec_v),
 .video_live(dec_live),.busy(dec_busy),.pictures(dec_pictures),.pickups(dec_pickups),.frames_late(dec_late),.vbuf_fill(dec_vbuf),
 .horizontal_size(dec_hsize),.vertical_size(dec_vsize),
 .seq_evt(dec_seq_evt),.gop_evt(dec_gop_evt),.pic_evt(dec_pic_evt),.field_evt(dec_field_evt),.end_evt(dec_end_evt),
 .seq_hsize(dec_seq_h),.seq_vsize(dec_seq_v),.seq_aspect(dec_seq_ar),.gop_time_code(dec_gop_tc),.pic_structure(dec_pic_ps));
pace_mpeg_status mpeg_status(.clk(clk_sys),.reset(soc_reset),
 .access(device_req && device_ready && !holding && !demux_selected),.we(iw),.addr(ia),.wdata(id),
 .hit(mpeg_hit),.rdata(mpeg_rdata),.irq(mpeg_irq),
 // The host-injected Guide backdrop is unrelated to the guest's broadcast ES; the
 // firmware's own DMA-fed ES is the guest's.
 .seq_evt(dec_seq_evt && (video_on || es_dma)),.gop_evt(dec_gop_evt && (video_on || es_dma)),
 .pic_evt(dec_pic_evt && (video_on || es_dma)),.field_evt(dec_field_evt),.end_evt(dec_end_evt && (video_on || es_dma)),
 .seq_hsize(dec_seq_h),.seq_vsize(dec_seq_v),.seq_aspect(dec_seq_ar),.gop_time_code(dec_gop_tc),.pic_structure(dec_pic_ps));
assign DDRAM2_CLK=clk_mem;
// MPEG-1 Layer II audio, 48 kHz from the core clock (the replayed broadcast is
// paced by the same clock, so production and consumption rates are equal).
reg [25:0] aud_acc=0;reg aud_ce=0;
always @(posedge clk_sys)begin
 aud_ce<=0;
 if(aud_acc+26'd48000>=26'd50000000)begin aud_acc<=aud_acc+26'd48000-26'd50000000;aud_ce<=1;end
 else aud_acc<=aud_acc+26'd48000;
end
wire signed [15:0] pcm_l,pcm_r;wire mp2_synced,mp2_err;
// PCM FIFO 2^10 pairs (21 ms): the broadcast is paced in real time, so the
// FIFO only absorbs frame-decode bursts (block RAM budget).
mp2_decode #(.PCM_AW(10)) mp2(.clk(clk_sys),.rst(audio_reset),.wr_en(aes_valid && !aes_full),.wr_data(aes_data),.full(aes_full),
 .aud_ce(aud_ce),.audio_l(pcm_l),.audio_r(pcm_r),.aud_valid(),.synced(mp2_synced),.err_unsupported(mp2_err),
 .fs_o(),.dbg_s_nz(),.dbg_pcm_nz(),.cp_step(1'b0),.cp_q());
assign AUDIO_L=!audio_reset && mp2_synced ? pcm_l : 16'd0;
assign AUDIO_R=!audio_reset && mp2_synced ? pcm_r : 16'd0;
assign AUDIO_S=1'b1;

wire [9:0] x,y;wire shown,hs,vs,field,ce;
wire [23:0] frame_rgb;wire video_ce,video_de,video_hs,video_vs,video_field;
// Video runs in its own 54 MHz domain: BT.601 13.5 MHz samples, 720 active
// per line, one sample per firmware OSD pixel.
wire raster_sync,raster_sync_field;
pace_pal576i601 raster(.clk(clk_video),.reset(!pll_locked),.sync(raster_sync && video_on_v),.sync_field(raster_sync_field),.ce_pixel(ce),.x(x),.y(y),.visible(shown),.hs(hs),.vs(vs),.field(field));
pace_guide_video601 scanout(.clk(clk_sys),.reset(soc_reset),.hold(holding),.osd_root(osd_root),
 .error(video_error),.frames(video_frames),.underruns(video_underruns),
 .mem_req(vq),.mem_addr(vad),.mem_accept(va),.mem_rvalid(vv),.mem_rdata(DDRAM_DOUT),
 .vclk(clk_video),.x(x),.y(y),.ce(ce),.visible(shown),.hs(hs),.vs(vs),.field(field),
 .out_ce(video_ce),.out_visible(video_de),.out_hs(video_hs),.out_vs(video_vs),.out_field(video_field),
 .rgb(frame_rgb),.key(osd_key),.background(osd_background));
// Decoded video under the OSD. While the firmware has video routed, the OSD
// raster follows the decoder's raster (same 625-line timing).
wire osd_key,osd_background;wire [23:0] mixed_rgb;
wire image_req,image_accept,image_rvalid,image_valid;
wire [28:0] image_addr;wire [7:0] image_burst;
wire [23:0] image_rgb;wire [31:0] image_underruns;
pace_video_image_plane image_plane(.clk(clk_sys),.reset(soc_reset),.bus_reset(core_reset),
 .hold(holding),.enable(cold_boot && !holding),
 .access(device_req && device_ready && !holding && !demux_selected),.we(iw),.io_addr(ia),.io_wdata(id),
 .hit(image_hit),.io_rdata(image_rdata),.mem_req(image_req),.mem_addr(image_addr),.mem_burst(image_burst),
 .mem_accept(image_accept),.mem_rvalid(image_rvalid),.mem_rdata(DDRAM_DOUT),
 .vclk(clk_video),.ce(ce),.visible(shown),.field(field),.x(x),.y(y),
 .rgb(image_rgb),.valid(image_valid),.underruns(image_underruns));
reg [2:0] video_on_s=0,still_on_s=0,live_s=0;
always @(posedge clk_video)begin
 video_on_s<={video_on_s[1:0],video_on};
 still_on_s<={still_on_s[1:0],(still_enable && still_present) || es_dma || guide_picture_held};
 live_s<={live_s[1:0],dec_live};
end
wire show_still=still_on_s[2] && live_s[2];
wire video_on_v=video_on_s[2] || show_still;
// After a channel change the decoder output is not a finished picture until
// the new channel's first I-frame is decoded (the raster otherwise shows a
// part-decoded / zero frame store, which is dark green). Keep the video plane
// black from the retune flush until three new pictures have been decoded, or
// for at most ~2 s. dec_pictures (clk_dec) crosses as bit 0: it toggles once
// per decoded picture, far slower than either clock.
reg [2:0] retune_s=0,pic_s=0;reg [1:0] retune_pics=0;reg retune_blank=0;reg [26:0] retune_timer=0;
always @(posedge clk_video)begin
 retune_s<={retune_s[1:0],retune_flush};
 pic_s<={pic_s[1:0],dec_pictures[0]};
 if(retune_s[2])begin retune_blank<=1;retune_pics<=0;retune_timer<=0;end
 else if(retune_blank)begin
  retune_timer<=retune_timer+1'b1;
  if(pic_s[2]!=pic_s[1] && retune_pics!=2'd3)retune_pics<=retune_pics+1'b1;
  if(retune_pics==2'd3 || retune_timer==27'd108000000)retune_blank<=0;
 end
end
pace_video_mix mixer(.clk_video(clk_video),.dec_r(dec_r),.dec_g(dec_g),.dec_b(dec_b),.dec_en(dec_en),.dec_vs(dec_vs),.dec_v(dec_v),
 .show_video(video_on_v && live_s[2] && !retune_blank),.sync(raster_sync),.sync_field(raster_sync_field),
 .osd_rgb(image_valid && (osd_key || osd_background) ? image_rgb:frame_rgb),
 .osd_key(!image_valid && (osd_key || (show_still && osd_background))),.osd_de(video_de),.rgb(mixed_rgb),.dbg_en(),.dbg_rgb());

// One outstanding read; it stays owned until its last beat. Only the blitter
// issues multi-beat bursts (source rows), every other master reads 1 beat.
reg [7:0] read_beats=0;
// Video, graphics, section writes, replay reads, CPU. Transport is rate limited.
reg read_pending=0;reg [3:0] read_owner=0;
wire [3:0] owner=vq?4'd2:image_req?4'd9:gq?4'd1:dq?4'd4:tq?4'd3:sq?4'd5:still_q?4'd6:xq?4'd7:hq?4'd8:4'd0;
wire request=vq || image_req || gq || dq || tq || sq || still_q || xq || hq || cq;
wire write_request=owner==4 || owner==5 || (owner==1 && gw) || (owner==0 && cw) || (owner==8 && hw);
wire accepted=request && !holding && !read_pending && !DDRAM_BUSY;
wire load_memory=ioctl_download && (ioctl_index<2 || ioctl_index==3);
wire download_store=load_memory && ioctl_wr && !DDRAM_BUSY && !read_pending && !clear_store && (ioctl_index!=3 || ioctl_addr<27'd67108864);
assign ioctl_wait=load_memory ? (DDRAM_BUSY || read_pending || clear_store) : 1'b0;
assign ca=accepted && owner==0;assign ga=accepted && owner==1;assign va=accepted && owner==2;
assign cv=DDRAM_DOUT_READY && read_pending && read_owner==0;
assign gv=DDRAM_DOUT_READY && read_pending && read_owner==1;
assign vv=DDRAM_DOUT_READY && read_pending && read_owner==2;
assign ta=accepted && owner==3;assign da=accepted && owner==4;assign sa=accepted && owner==5;
assign tv=DDRAM_DOUT_READY && read_pending && read_owner==3;
assign still_a=accepted && owner==6;
assign still_v=DDRAM_DOUT_READY && read_pending && read_owner==6;
assign xa=accepted && owner==7;
assign xv=DDRAM_DOUT_READY && read_pending && read_owner==7;
assign ha=accepted && owner==8;
assign hv=DDRAM_DOUT_READY && read_pending && read_owner==8;
assign image_accept=accepted && owner==9;
assign image_rvalid=DDRAM_DOUT_READY && read_pending && read_owner==9;
always @(posedge clk_sys)begin
 if(core_reset)read_pending<=0;
 else begin
  if(DDRAM_DOUT_READY && read_pending)begin if(read_beats<=8'd1)read_pending<=0;else read_beats<=read_beats-8'd1;end
  if(accepted && !write_request)begin read_pending<=1;read_owner<=owner;read_beats<=owner==1 ? gburst : owner==0 ? cburst : owner==9 ? image_burst:8'd1;end
 end
end
// Guest RAM clear (cold boot). Each write is an Avalon-MM write held - address, data and write
// asserted - until the port accepts it (DDRAM_BUSY low at the clock edge); write is never taken
// away while the port is stalling it. Platform rule of the MiSTer DDR3 (HPS FPGA-to-SDRAM) port:
// the first version raised write only in cycles the port was not busy, so a write could be
// withdrawn while stalled; on hardware the port accepted 8 back-to-back writes (its write queue)
// and then stayed busy for good (boot monitor rows, V079D, 18 Nov 2026).
always @(posedge clk_sys)
 if(core_reset)begin ram_clearing<=0;ram_cleared<=0;clear_index<=0;clear_we<=0;end
 else if(cold_boot && loaded_flash && !ram_cleared && !ram_clearing)ram_clearing<=1;
 else if(ram_clearing)begin
  if(clear_we)begin
   if(!DDRAM_BUSY)begin
    if(&clear_index)begin clear_we<=0;ram_clearing<=0;ram_cleared<=1;end
    else begin clear_index<=clear_index+1'b1;clear_we<=!ioctl_download;end
   end
  end else if(!ioctl_download && !read_pending)clear_we<=1;
 end
assign DDRAM_ADDR=clear_store ? 29'h06000000+{8'd0,clear_index} : download_store ?
 (ioctl_index==0 ? 29'h06400000+{8'd0,ioctl_addr[20:3]} : ioctl_index==3?29'h06600000+{5'd0,ioctl_addr[26:3]}:29'h06000000+{5'd0,ioctl_addr[23:3]}) :
 owner==2?vad:owner==9?image_addr:owner==1?gad:owner==4?dad:owner==3?tad:owner==5?sad:owner==6?still_addr:owner==7?xad:owner==8?had:cad;
assign DDRAM_DIN=clear_store ? 64'd0 : download_store ? ({48'd0,ioctl_dout}<<(ioctl_addr[2:0]*8)) : owner==4?dwd:owner==5?swd:owner==1?gwd:owner==8?hwd:cwd;
assign DDRAM_BE=clear_store ? 8'hff : download_store ? (8'h03<<ioctl_addr[2:0]) : owner==4?dbe:owner==5?sbe:owner==0?cbe:owner==1?gbe:owner==8?hbe:8'hff;
assign DDRAM_WE=clear_store || download_store || (accepted && write_request);
assign DDRAM_BURSTCNT=(clear_store || download_store) ? 8'd1 :
                      (owner==1 && !write_request) ? gburst :
                      (!download_store && owner==0 && !write_request) ? cburst :
                      (owner==9 && !write_request) ? image_burst:8'd1;
assign DDRAM_RD=accepted && !write_request;
// Start-up diagnostics on the boot monitor (shown while the core is held), display only:
//  LAST RAM STORE ADDRESS  = {cold,clearing,cleared,flash | ram,state,ee_loading,download |
//                             DDR busy,read pending,EEPROM mounted,0 | clear position[20:1]}
//  LAST EMMA WRITE ADDRESS = longest run of DDR-busy clk_sys cycles
//  LAST EMMA WRITE DATA    = DDR writes accepted (downloads and the RAM clear)
//  EMMA REGISTER WRITES    = OSD status bits [31:0] as received
//  LAST EMMA READ ADDRESS  = {last download index[7:0], last download address[23:0]}
reg [31:0] busy_run=0,busy_run_max=0,ddr_writes_seen=0;
always @(posedge clk_sys)begin
 busy_run<=DDRAM_BUSY ? busy_run+1'b1 : 32'd0;
 if(busy_run>busy_run_max)busy_run_max<=busy_run;
 if(DDRAM_WE && !DDRAM_BUSY)ddr_writes_seen<=ddr_writes_seen+1'b1;
end
assign last_ram={cold_boot,ram_clearing,ram_cleared,loaded_flash,loaded_ram,loaded_state,ee_loading,ioctl_download,
                 DDRAM_BUSY,read_pending,ee_mounted,1'b0,clear_index[20:1]};
assign mmio_address=busy_run_max;assign mmio_value=ddr_writes_seen;assign mmio_writes=status[31:0];
assign mmio_read={last_download_index[7:0],last_download_address[23:0]};

wire [7:0] monitor_r,monitor_g,monitor_b;
// Diagnostic monitor text reads core-domain counters asynchronously; a value
// may tear for one frame, which is acceptable for this display-only screen.
pace_boot_monitor monitor(.clk(clk_video),.x(x),.y(y),.pc(pc),.instruction(inst),.retired(retired),
 .ram_writes(ram_writes),.last_ram_address(last_ram),.last_mmio_address(mmio_address),.last_mmio_value(mmio_value),
 .last_mmio_read(mmio_read),.mmio_writes(mmio_writes),.interrupt_count(interrupt_count),
 .guessed_reads(key_count),.halt_code(halt_code),.mips16(mips16),.full_flash_loaded(loaded_flash),
 .mmio_policy(2'd1),.r(monitor_r),.g(monitor_g),.b(monitor_b));
wire diagnostics=status[3] || holding || halt_code!=0;
assign CLK_VIDEO=clk_video;
assign CE_PIXEL=diagnostics?ce:video_ce;
assign VGA_HS=diagnostics?hs:video_hs;assign VGA_VS=diagnostics?vs:video_vs;
assign VGA_DE=diagnostics?shown:video_de;assign VGA_F1=diagnostics?field:video_field;
assign VGA_R=diagnostics?(shown?monitor_r:8'd0):mixed_rgb[23:16];
assign VGA_G=diagnostics?(shown?monitor_g:8'd0):mixed_rgb[15:8];
assign VGA_B=diagnostics?(shown?monitor_b:8'd0):mixed_rgb[7:0];
assign LED_USER=halt_code!=0?field:retired[21];
// Diagnostic MMIO trace: every access to the EMMA A/V decoder pages
// (B0002xxx, B0008xxx) and demux writes outside the busy section-ring set.
wire trace_demux=demux_selected && iw && ia[11:0]!=12'h0b8 && ia[11:0]!=12'h124 && ia[11:0]!=12'h128 &&
                 ia[11:0]!=12'h144 && ia[11:0]!=12'h148 && ia[11:4]!=8'h0d;
// Include handshake/clock edges for the first byte and startup status command 52.
// Keeping this window narrow avoids hiding frame bytes in UART overflow.
wire trace_serial_window=serial_frames==0 || serial_frames==2 || serial_frames==3 || serial_frames==8 || serial_frames==9;
wire trace_serial=ia==32'hb2009010 || (trace_serial_window && (ia==32'hb2009020 || ia==32'hb200a000));
// Demodulator (I2C 18/19) register traffic, and DMA controller set-up/status (B0009xxx).
wire trace_lsi=(ia[31:12]==20'hb2006 && (lsi_bus || (iw && ia==32'hb2006040))) || ia[31:12]==20'hb0009;
// The decoder ISR's per-field status reads and acknowledges (B0002480-8C) are left out: at
// 50 fields/s they filled the trace FIFO and other events were dropped.
wire trace_status=ia[31:4]==28'hb000248;
wire trace_boot_fifo=ia==32'hb00020b0 || ia==32'hb00020b8;
wire trace_event=device_req && device_ready && !holding && !trace_status && !trace_boot_fifo &&
                 (ia[31:12]==20'hb0002 || ia[31:12]==20'hb0004 || (iw && ia[31:12]==20'hb0006) || ia[31:12]==20'hb0008 || trace_demux || trace_serial || trace_lsi);
// Diagnostics: decoder sequence-end events (raw, and as gated to the EMMA status block),
// sequence headers, and the memory-ES routing state, in the telemetry WD word.
reg [7:0] diag_end_raw=0,diag_end_gated=0,diag_seq_raw=0;
always @(posedge clk_sys)begin
 if(dec_end_evt)diag_end_raw<=diag_end_raw+1'b1;
 if(dec_end_evt && (video_on || es_dma))diag_end_gated<=diag_end_gated+1'b1;
 if(dec_seq_evt)diag_seq_raw<=diag_seq_raw+1'b1;
end
wire [7:0] diag_flags={es_dma,dma_video_es,video_on,es_memory,decoder_flush,still_enable,dec_live,decoder_ready};
pace_debug_uart #(.EXTRA_FP(1),.EXTRA_VIDEO(1)
`ifdef PACE_TELETEXT_TEST
 ,.EXTRA_TTX(1)
`endif
) telemetry(.clk(clk_sys),.reset(!pll_locked),.tx(UART_TXD),
`ifdef PACE_TELETEXT_TEST
 .ttx_state(ttx_status),
`else
 .ttx_state(32'd0),
`endif
 .fp_state(fp_debug),.video_state(decoder_memory_debug),
 .pc(pc),.instruction(inst),.retired(retired),.ram_writes(ram_writes),
 .mmio_address({gpu_count[15:0],ts_sections[15:0]}),.mmio_value({diag_end_raw,diag_end_gated,diag_seq_raw,diag_flags}),
 .mmio_read({dec_pictures[7:0],dec_vbuf,video_on,audio_on,dec_live,mp2_synced,mp2_err,dec_busy,2'd0,ves_dropped[7:0]}),.interrupt_count(interrupt_count),
 .guessed_reads(streaming ? {stream_underruns[15:0],stream_written[25:10]-stream_played[25:10]} : ts_packets),.mmio_policy(2'd1),.halt_code(halt_code),.mips16(mips16),.full_flash_loaded(loaded_flash),
 .ev_valid(trace_event),.ev_we(iw),.ev_addr(ia),.ev_data(iw ? id : (demux_selected ? dir : pir)),.prof(trace_page_data),.prof_sent(trace_next),.prof_fast(trace_frozen));
endmodule

