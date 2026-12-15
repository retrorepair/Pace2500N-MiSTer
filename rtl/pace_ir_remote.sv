// SPDX-License-Identifier: GPL-3.0-only
// Sky / Sky+ / Sky+ HD infrared handset on a MiSTer USER_IO (SNAC) pin.
//
// On the real 2500N the IR receiver goes to the front-panel controller, which
// decodes the handset and passes each button's command byte to the main CPU as
// a framed serial message (RX opcode 02, see re/APPLICATION_HANDOFF_INVESTIGATION.md).
// pace_guide_peripherals already models that message for the keyboard path, so
// this module only has to do the controller's IR half: decode the handset and
// produce the same event_valid / event_pressed / remote_code as
// pace_keyboard_remote. The command byte is passed through unchanged: the
// keyboard table (KEYBOARD_REMOTE_MAP.md) already uses the handset's own codes.
//
// Handset protocol: Philips RC6 mode 6, 20 data bits ("RC6-6-20"), 36 kHz,
// T = 444.4 us, MSB first:
//   leader 6T mark + 2T space, start bit (1), mode bits 110, trailer/toggle bit
//   (double width, always 0 on Sky), device[8], subdevice[4], command[8].
//   Manchester: a 1 is mark then space, a 0 is space then mark.
//
// Original Digibox handset: device 0, subdevice 0. Sky+ HD handset (as captured
// on hardware with SignalTap): device 5, subdevice 12. Devices 0 and 5 are
// accepted, with any subdevice.
//
// Input: a TSOP-style demodulating receiver (36 kHz part preferred, 3.3 V
// supply), open-collector/active-low output: low = carrier = "mark".

// ---------------------------------------------------------------------------
// RC6 mode 6 / 20-bit frame decoder.
// Bits are sampled in the middle of each cell's first half and the timing is
// re-synchronised on every mid-cell edge (there always is one in Manchester),
// so handset clock tolerance and receiver pulse stretching do not accumulate.
module pace_ir_rc6 #(parameter integer CLK_HZ=50000000)(
 input wire clk,reset,
 input wire ir_n,                     // receiver output, low = mark
 output reg frame_valid=0,            // one clk: a complete mode-6 frame
 output reg [7:0] device=0,
 output reg [3:0] subdevice=0,
 output reg [7:0] command=0,
 output reg toggle=0
);
 localparam integer T=CLK_HZ/2250;    // 444.4 us = 1/2250 s
 localparam integer H=T/2;
 localparam [17:0] T_H=H,T_1=T,T_1H=T+H,T_1Q=T+T/4,T_2=2*T,T_2H=2*T+H,T_2TQ=2*T+3*T/4,
                   T_3=3*T,T_3H=3*T+H,T_5=5*T,T_7=7*T;
 localparam [2:0] IDLE=3'd0,LEAD_MARK=3'd1,LEAD_SPACE=3'd2,START_MARK=3'd3,BITS=3'd4;
 reg [2:0] sync_in=3'b111;
 always @(posedge clk)sync_in<={sync_in[1:0],ir_n};
 wire mark=!sync_in[2];
 reg mark_q=0;
 wire mark_start=mark && !mark_q,mark_end=!mark && mark_q,edge_seen=mark!=mark_q;
 reg [2:0] state=IDLE;
 reg [17:0] t=0;                      // clk cycles since the last reference edge
 reg [4:0] idx=0;                     // 0-2 mode, 3 trailer, 4-23 data
 reg sampled=0;
 reg [23:0] bits=0;
 // Sample point and end of the mid-cell edge window, from the previous mid-cell edge:
 //  normal after normal:  sample 1.5T, mid edge at 2T
 //  trailer (2T halves):  sample 2T,   mid edge at 3T
 //  first data bit after the trailer: sample 2.5T, mid edge at 3T
 wire [17:0] sample_at=idx==5'd3 ? T_2 : idx==5'd4 ? T_2H : T_1H;
 wire [17:0] window_end=idx==5'd3 || idx==5'd4 ? T_3H : T_2H;
 always @(posedge clk)begin
  mark_q<=mark;
  frame_valid<=0;
  if(t!=18'h3ffff)t<=t+1'b1;
  if(reset)begin state<=IDLE;t<=0;end
  else case(state)
   IDLE:if(mark_start)begin state<=LEAD_MARK;t<=0;end
   LEAD_MARK:                         // 6T mark (accept 5T..7T)
    if(mark_end)begin
     if(t>=T_5 && t<=T_7)begin state<=LEAD_SPACE;t<=0;end else state<=IDLE;
    end else if(t>T_7)state<=IDLE;
   LEAD_SPACE:                        // 2T space (accept 1.25T..2.75T)
    if(mark_start)begin
     t<=0;
     state<=(t>=T_1Q && t<=T_2TQ) ? START_MARK : LEAD_MARK;
    end else if(t>T_3)state<=IDLE;
   START_MARK:                        // start bit (1): mark T, its mid edge is mark->space
    if(mark_end)begin
     if(t>=T_H && t<=T_1H)begin state<=BITS;t<=0;idx<=0;sampled<=0;end else state<=IDLE;
    end else if(t>T_1H)state<=IDLE;
   BITS:begin
    if(!sampled && t>=sample_at)begin bits<={bits[22:0],mark};sampled<=1;end
    if(sampled && edge_seen && t<=window_end)begin
     t<=0;sampled<=0;idx<=idx+1'b1;
     if(idx==5'd23)begin
      state<=IDLE;
      if(bits[23:21]==3'b110)begin     // mode 6
       frame_valid<=1;toggle<=bits[20];
       device<=bits[19:12];subdevice<=bits[11:8];command<=bits[7:0];
      end
     end
    end else if(t>window_end)state<=IDLE;
   end
   default:state<=IDLE;
  endcase
 end
endmodule

// ---------------------------------------------------------------------------
// Handset frames -> key events.
// The handset repeats its frame while a button is held and its toggle bit never
// changes, so a press is a frame after a gap of RELEASE_MS without frames.
// Held navigation and channel keys repeat like a keyboard. Presses are at least
// REPEAT_MS apart in the worst case, far slower than the 16-entry key queue in
// pace_guide_peripherals drains, so a held button cannot overflow it.
module pace_ir_remote #(
 parameter integer CLK_HZ=50000000,
 parameter integer RELEASE_MS=160,      // gap that ends a press (handset repeat period is ~100 ms)
 parameter integer REPEAT_DELAY_MS=500,
 parameter integer REPEAT_MS=200
)(
 input wire clk,reset,enable,
 input wire ir_n,
 output reg event_valid=0,event_pressed=0,
 output reg [7:0] remote_code=0,
 output reg [31:0] frame_count=0,       // every decoded frame, accepted or not (diagnostics)
 output reg [19:0] last_frame=0         // {device,subdevice,command} of the last frame
);
 wire frame_valid,toggle;wire [7:0] device,command;wire [3:0] subdevice;
 pace_ir_rc6 #(.CLK_HZ(CLK_HZ)) rc6(.clk(clk),.reset(reset),.ir_n(ir_n),
  .frame_valid(frame_valid),.device(device),.subdevice(subdevice),.command(command),.toggle(toggle));
 wire accept=frame_valid && enable && (device==8'h00 || device==8'h05);
 function automatic repeats(input [7:0] code);
  repeats=code==8'h20 || code==8'h21 ||          // channel + / -
          (code>=8'h58 && code<=8'h5B);           // up, down, left, right
 endfunction
 // 1 kHz tick
 localparam integer MS=CLK_HZ/1000;
 reg [$clog2(MS)-1:0] ms_div=0;reg ms=0;
 always @(posedge clk)begin
  ms<=0;
  if(ms_div==MS-1)begin ms_div<=0;ms<=1;end else ms_div<=ms_div+1'b1;
 end
 localparam [9:0] REL=RELEASE_MS,RDLY=REPEAT_DELAY_MS,RGAP=REPEAT_DELAY_MS-REPEAT_MS;
 reg held=0;reg [7:0] held_code=0;reg [9:0] gap_ms=0,repeat_ms=0;
 reg press_next=0;                    // press of held_code on the next clock (after a release)
 always @(posedge clk)begin
  event_valid<=0;press_next<=0;
  if(frame_valid)begin frame_count<=frame_count+1'b1;last_frame<={device,subdevice,command};end
  if(reset || !enable)begin
   if(held)begin event_valid<=1;event_pressed<=0;remote_code<=held_code;end
   held<=0;gap_ms<=0;repeat_ms<=0;
  end else if(press_next)begin
   event_valid<=1;event_pressed<=1;remote_code<=held_code;
  end else if(accept && (!held || command!=held_code))begin
   // a new button: press it; if another was still held (no gap), release that
   // first and press the new one on the next clock
   if(held)begin event_valid<=1;event_pressed<=0;remote_code<=held_code;press_next<=1;end
   else begin event_valid<=1;event_pressed<=1;remote_code<=command;end
   held<=1;held_code<=command;gap_ms<=0;repeat_ms<=0;
  end else if(accept)gap_ms<=0;       // same button still held
  else if(held && ms)begin
   if(gap_ms>=REL)begin
    held<=0;event_valid<=1;event_pressed<=0;remote_code<=held_code;
   end else begin
    gap_ms<=gap_ms+1'b1;
    if(repeat_ms!=10'h3ff)repeat_ms<=repeat_ms+1'b1;
    if(repeats(held_code) && repeat_ms==RDLY)begin
     event_valid<=1;event_pressed<=1;remote_code<=held_code;repeat_ms<=RGAP;
    end
   end
  end
 end
endmodule
