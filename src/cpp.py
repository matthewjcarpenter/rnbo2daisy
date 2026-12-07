import re


PREAMBLE = """\
#include <cmath>
#include <cstring>

#include "daisy_seed.h"
#include "tlsf.h"

#define RNBO_USE_FLOAT32
#define RNBO_NOTHROW
#define RNBO_FIXEDLISTSIZE 64
#define RNBO_USECUSTOMALLOCATOR

#include "export/@SRC@"

// RNBO allocations go to a tlsf pool in the Seed's 64 MB SDRAM, so nothing
// large ever lands on the stack.
tlsf_t myPool;
#define POOLSIZE (64 * 1024 * 1024)

namespace RNBO
{
	namespace Platform
	{
		void *malloc(size_t size) { return tlsf_malloc(myPool, size); }
		void free(void *ptr) { tlsf_free(myPool, ptr); }
		void *realloc(void *ptr, size_t size) { return tlsf_realloc(myPool, ptr, size); }
		void *calloc(size_t count, size_t size)
		{
			auto mem = malloc(count * size);
			memset(mem, 0, count * size);
			return mem;
		}
	}
}

using namespace daisy;

static const size_t vectorsize = 64;

DaisySeed hw;
"""

# Separate from PREAMBLE: rnbomatic<MidiEngine> needs MidiEngine complete first.
PATCHER = """
RNBO::rnbomatic<@ENGINE@> rnbo;

#define NOP4() __asm__ volatile("nop\\n nop\\n nop\\n nop")
"""

KNOBS = """
constexpr float SMOOTHING = @SMOOTHING@;
constexpr float DEADBAND = @DEADBAND@;

struct Knob { uint8_t adc; int8_t mux; long param; bool invert; float shape; float smoothed; float lastSent; };
static Knob knobs[] = {
@ROWS@
};
constexpr int NUM_KNOBS = sizeof(knobs) / sizeof(knobs[0]);

static inline float ReadKnob(const Knob &k)
{
	return k.mux < 0 ? hw.adc.GetFloat(k.adc) : hw.adc.GetMuxFloat(k.adc, k.mux);
}

static void UpdateKnobs()
{
	for (auto &k : knobs)
	{
		k.smoothed += SMOOTHING * (ReadKnob(k) - k.smoothed);
		float v = k.invert ? 1.0f - k.smoothed : k.smoothed;
		if (k.shape != 1.0f)
			v = powf(v, k.shape);
		if (fabsf(v - k.lastSent) > DEADBAND)
		{
			rnbo.setParameterValueNormalized(k.param, v);
			k.lastSent = v;
		}
	}
}
"""

DIGITAL = """
// momentary: 1 while held. toggle: flips on each press and stays.
enum { MODE_MOMENTARY = 0, MODE_TOGGLE = 1 };

struct Digital { long param; uint8_t mode; bool state; };

static inline void SendDigital(Digital &d, bool rising, bool falling)
{
	if (d.mode == MODE_TOGGLE)
	{
		if (rising)
		{
			d.state = !d.state;
			rnbo.setParameterValueNormalized(d.param, d.state ? 1.0f : 0.0f);
		}
	}
	else if (rising)
	{
		d.state = true;
		rnbo.setParameterValueNormalized(d.param, 1.0f);
	}
	else if (falling)
	{
		d.state = false;
		rnbo.setParameterValueNormalized(d.param, 0.0f);
	}
}
"""

BUTTONS = """
// daisy::Switch debounces in software by shifting one bit per scan into a
// uint8_t. RisingEdge() is state_ == 0x7f and FallingEdge() is 0x80, so an
// edge needs 7 agreeing reads: about @MS@ ms at the @HZ@ Hz scan rate.
// (Pressed() == 0xff needs all 8.) Each edge fires exactly once in each
// direction, so a bouncing contact cannot send a burst. No RC network needed.
constexpr int NUM_BUTTONS = @N@;
static Switch btnSw[NUM_BUTTONS];
static Digital btn[NUM_BUTTONS] = {
@ROWS@
};

static void UpdateButtons()
{
	for (int i = 0; i < NUM_BUTTONS; i++)
	{
		btnSw[i].Debounce();
		SendDigital(btn[i], btnSw[i].RisingEdge(), btnSw[i].FallingEdge());
	}
}
"""

SHIFTREG = """
// 74HC165 chain. Bit 0 is the first bit shifted out of the pin nearest the Seed.
// Debounce: the whole word must read the same for SR_SETTLE scans before any
// change counts, about @MS@ ms at the @HZ@ Hz scan rate.
// One counter covers the whole word, so a chattering input delays a change on
// another input by up to the same window.
// SR_SETTLE is counted in scans, so its real duration tracks the block rate.
constexpr int SR_BITS = @BITS@;
constexpr bool SR_LOW = @LOW@;
constexpr int SR_SETTLE = @SETTLE@;
constexpr uint32_t SR_MASK = @MASK@;

static GPIO srLoad, srClock, srData;
static uint32_t srRaw, srLast;
static int srSteady;

struct SrInput { uint8_t bit; Digital d; };
static SrInput srIn[] = {
@ROWS@
};

static uint32_t ReadShiftReg()
{
	srLoad.Write(false); // PL low latches the parallel inputs
	NOP4();
	srLoad.Write(true);
	uint32_t v = 0;
	for (int i = 0; i < SR_BITS; i++)
	{
		if (srData.Read())
			v |= 1u << i;
		srClock.Write(true); // rising edge shifts the next bit out
		NOP4();
		srClock.Write(false);
	}
	// Mask after inverting so unused high bits stay 0 and match srLast at boot.
	return (SR_LOW ? ~v : v) & SR_MASK;
}

static void UpdateShiftReg()
{
	uint32_t v = ReadShiftReg();
	if (v != srRaw)
	{
		srRaw = v;
		srSteady = 0;
		return;
	}
	if (srSteady < SR_SETTLE)
	{
		srSteady++;
		return;
	}
	uint32_t changed = v ^ srLast;
	if (!changed)
		return;
	srLast = v;
	for (auto &s : srIn)
		if ((changed >> s.bit) & 1u)
		{
			bool on = (v >> s.bit) & 1u;
			SendDigital(s.d, on, !on);
		}
}
"""

MIDI_DECL = """
// MIDI on @WIRE@.
//
// This talks to libDaisy's transport directly rather than through MidiHandler,
// for two reasons, both still true on libDaisy v9.0.0 and on master.
// MidiParser reads MidiEvent::sc_type while parsing channel messages and never
// clears it, so one MTC quarter frame or song select makes every later note on
// finish a byte early and arrive twice, carrying the previous message's
// velocity. And its event queue spends 37 KB of DTCMRAM holding messages that
// get taken apart and immediately reassembled, because RNBO wants the raw
// bytes either way. Do not swap this for MidiHandler without
// checking that sc_type is fixed upstream.
static @TRANSPORT@ midiPort;
"""

MIDI_RX = """
// The transport hands over raw bytes from its receive interrupt, which can
// preempt the audio callback, so they are only parked here. They are assembled
// in the audio callback, beside the knob and button writes, so the patcher is
// still only ever touched from one place.
constexpr size_t MIDI_RX_BYTES = @RX@;

static volatile uint8_t midiRx[MIDI_RX_BYTES];
static volatile size_t midiRxHead, midiRxTail;
static volatile uint32_t midiRxLost;

static void MidiRxCallback(uint8_t *data, size_t size, void *)
{
	size_t head = midiRxHead;
	for (size_t i = 0; i < size; i++)
	{
		size_t next = (head + 1) % MIDI_RX_BYTES;
		if (next == midiRxTail)
		{
			midiRxLost++;
			break;
		}
		midiRx[head] = data[i];
		head = next;
	}
	midiRxHead = head;
}

// Called from main(): the receiver shuts itself down on an overrun, so it has
// to be restarted. The assembler below needs no matching reset, because every
// state it can be in is left behind by the next status byte.
static void MidiListen()
{
	if (!midiPort.RxActive())
	{
		midiPort.FlushRx();
		midiPort.StartRx(MidiRxCallback, nullptr);
	}
}
"""

MIDI_RING = """
// RNBO emits MIDI from inside rnbo.process(), which runs in the audio
// interrupt, and both transports block while they transmit: one MIDI byte takes
// 320 us on the wire, a quarter of the 1.333 ms audio block. So the emitting
// side only appends to this ring and main() does the transmitting. One writer
// (audio) and one reader (main loop), so no lock is needed.
constexpr size_t MIDI_RING_BYTES = @RING@;

static volatile uint8_t midiRing[MIDI_RING_BYTES];
static volatile size_t midiRingHead, midiRingTail;
static volatile uint32_t midiDropped;

// A message is appended whole or not at all, so a full ring never cuts one in
// half. midiDropped counts the lost messages; `debug` prints the running total.
static void MidiQueue(const uint8_t *msg, size_t len)
{
	size_t head = midiRingHead;
	size_t room = (midiRingTail + MIDI_RING_BYTES - head - 1) % MIDI_RING_BYTES;
	if (len == 0)
		return;
	if (len > room)
	{
		midiDropped++;
		return;
	}
	for (size_t i = 0; i < len; i++)
	{
		midiRing[head] = msg[i];
		head = (head + 1) % MIDI_RING_BYTES;
	}
	midiRingHead = head;
}

// Called from main(), never from the audio callback, because Tx blocks until
// the bytes are gone.
static void SendQueuedMidi()
{
	uint8_t chunk[32];
	size_t n = 0, tail = midiRingTail;
	while (n < sizeof(chunk) && tail != midiRingHead)
	{
		chunk[n++] = midiRing[tail];
		tail = (tail + 1) % MIDI_RING_BYTES;
	}
	if (n == 0)
		return;
	midiPort.Tx(chunk, n);
	midiRingTail = tail;
}
"""

MIDI_ENGINE = """
// A patcher's MIDI output reaches the outside world through its engine, so this
// one replaces the default MinimalEngine. RNBO_MinimalEngine.h names
// sendMidiEvent and sendMidiEventList as the override points for exactly this.
constexpr int MIDI_OUT_PORT = @OUTPORT@; // -1 sends every port
constexpr int MIDI_OUT_CHANNEL = @OUTCHAN@; // -1 keeps the patch's own channel
constexpr size_t MIDI_LIST_MAX = 64; // = RNBO_FIXEDLISTSIZE

// sendMidiEvent always hands over three bytes without saying how many count, so
// the length comes from the status byte, as in the MIDI spec.
static inline size_t MidiMessageLength(uint8_t status)
{
	if (status >= 0xF8 || status == 0xF6)
		return 1;
	if (status == 0xF1 || status == 0xF3)
		return 2;
	if (status == 0xF2)
		return 3;
	uint8_t kind = status & 0xF0;
	return (kind == 0xC0 || kind == 0xD0) ? 2 : 3;
}

static void MidiSend(uint8_t *msg, size_t len)
{
	if (MIDI_OUT_CHANNEL >= 0 && msg[0] >= 0x80 && msg[0] < 0xF0)
		msg[0] = (uint8_t)((msg[0] & 0xF0) | (uint8_t)MIDI_OUT_CHANNEL);
	MidiQueue(msg, len);
}

class MidiEngine : public RNBO::MinimalEngine<>
{
public:
	MidiEngine(RNBO::PatcherInterface *patcher) : RNBO::MinimalEngine<>(patcher) {}

	void sendMidiEvent(int port, int b1, int b2, int b3, RNBO::MillisecondTime) override
	{
		if (MIDI_OUT_PORT >= 0 && port != MIDI_OUT_PORT)
			return;
		uint8_t msg[3] = {(uint8_t)b1, (uint8_t)b2, (uint8_t)b3};
		MidiSend(msg, MidiMessageLength(msg[0]));
	}

	void sendMidiEventList(int port, const RNBO::list &data, RNBO::MillisecondTime) override
	{
		if (MIDI_OUT_PORT >= 0 && port != MIDI_OUT_PORT)
			return;
		size_t len = (size_t)data.length;
		if (len == 0)
			return;
		if (len > MIDI_LIST_MAX)
		{
			midiDropped++;
			return;
		}
		uint8_t msg[MIDI_LIST_MAX];
		for (size_t i = 0; i < len; i++)
			msg[i] = (uint8_t)(int)data[i];
		MidiSend(msg, len);
	}
};
"""

MIDI_IN = """
// Raw bytes in, whole MIDI messages out. A real-time byte (0xF8-0xFF) is passed
// straight through without disturbing the message being assembled and without
// cancelling running status, which is what the MIDI spec requires and what
// makes a clock-sending sequencer safe to plug in.
constexpr int MIDI_IN_PORT = @INPORT@;
constexpr int MIDI_IN_CHANNEL = @INCHAN@; // -1 accepts every channel
constexpr bool MIDI_IN_CLOCK = @CLOCK@; // clock, start/stop, song position
constexpr bool MIDI_IN_SYSEX = @SYSEX@;
constexpr size_t MIDI_IN_MAX = @MSGMAX@; // longest message assembled here
constexpr int MIDI_IN_PER_BLOCK = @PERBLOCK@; // bytes read per audio block

static uint8_t midiMsg[MIDI_IN_MAX]; // the message being assembled
static size_t midiMsgLen; // bytes in midiMsg, status byte included
static size_t midiMsgWant; // how many it will take
static uint8_t midiRunning; // last channel status byte, 0 if none
static bool midiInSysex;
static bool midiSysexFits; // cleared once a sysex has outgrown midiMsg

// Total message length for a status byte, per the MIDI spec. 0xF0 is variable
// and handled separately.
static size_t MidiExpect(uint8_t status)
{
	if (status < 0xF0)
		return ((status & 0xF0) == 0xC0 || (status & 0xF0) == 0xD0) ? 2 : 3;
	if (status == 0xF2)
		return 3;
	if (status == 0xF1 || status == 0xF3)
		return 2;
	return 1; // 0xF6, and 0xF4/0xF5/0xF7 which are dropped
}

static void MidiDeliver(const uint8_t *msg, size_t len)
{
	// The channel filter applies only to the channel messages: clock and sysex
	// carry no channel.
	if (MIDI_IN_CHANNEL >= 0 && msg[0] < 0xF0
		&& (msg[0] & 0x0F) != (uint8_t)MIDI_IN_CHANNEL)
		return;
@BODY@
}

static void MidiByte(uint8_t b)
{
	if (b >= 0xF8) // real time: may land anywhere, disturbs nothing
	{
		if (MIDI_IN_CLOCK)
			MidiDeliver(&b, 1);
		return;
	}

	if (b >= 0x80) // a status byte
	{
		if (midiInSysex)
		{
			midiInSysex = false;
			if (b == 0xF7)
			{
				// RNBO wants the message as it came off the wire, so the 0xF0
				// and 0xF7 that frame it are kept.
				if (midiSysexFits && midiMsgLen < MIDI_IN_MAX)
				{
					midiMsg[midiMsgLen++] = 0xF7;
					MidiDeliver(midiMsg, midiMsgLen);
				}
				midiMsgLen = 0;
				return;
			}
			midiMsgLen = 0; // any other status byte abandons the sysex
		}
		// A channel status byte becomes the running status and a system common
		// one cancels it. Real time returned above, so it can do neither.
		midiRunning = b < 0xF0 ? b : 0;
		if (b == 0xF0)
		{
			midiInSysex = true;
			midiSysexFits = MIDI_IN_SYSEX;
			midiMsg[0] = 0xF0;
			midiMsgLen = 1;
			return;
		}
		midiMsgWant = MidiExpect(b);
		if (midiMsgWant == 1)
		{
			// 0xF6 is the only single-byte message worth passing on. 0xF4,
			// 0xF5 and a stray 0xF7 are dropped.
			if (b == 0xF6 && MIDI_IN_CLOCK)
				MidiDeliver(&b, 1);
			midiMsgLen = 0;
			return;
		}
		midiMsg[0] = b;
		midiMsgLen = 1;
		return;
	}

	// a data byte
	if (midiInSysex)
	{
		if (!midiSysexFits)
			return;
		if (midiMsgLen + 1 < MIDI_IN_MAX) // leave room for the closing 0xF7
			midiMsg[midiMsgLen++] = b;
		else
			midiSysexFits = false; // too long, so drop the whole message
		return;
	}
	if (midiMsgLen == 0)
	{
		if (midiRunning == 0)
			return; // a data byte with nothing to attach it to
		midiMsg[0] = midiRunning;
		midiMsgLen = 1;
		midiMsgWant = MidiExpect(midiRunning);
	}
	midiMsg[midiMsgLen++] = b;
	if (midiMsgLen < midiMsgWant)
		return;
	if (midiMsg[0] < 0xF0 || MIDI_IN_CLOCK) // system common follows the clock key
		MidiDeliver(midiMsg, midiMsgLen);
	midiMsgLen = 0; // midiRunning still holds the status for the next one
}

static void UpdateMidiIn()
{
	for (int i = 0; i < MIDI_IN_PER_BLOCK && midiRxHead != midiRxTail; i++)
	{
		size_t tail = midiRxTail;
		uint8_t b = midiRx[tail];
		midiRxTail = (tail + 1) % MIDI_RX_BYTES;
		MidiByte(b);
	}
}
"""

GAIN = """
	for (size_t i = 0; i < size; i++)
	{
		for (int ch = 0; ch < 2; ch++)
		{
			float o = out[ch][i] * OUTPUT_GAIN;
			out[ch][i] = fminf(1.0f, fmaxf(-1.0f, o));
		}
	}
"""

INIT = """int main(void)
{
	hw.Init();
	hw.SetAudioBlockSize(vectorsize);
	hw.SetAudioSampleRate(SaiHandle::Config::SampleRate::SAI_48KHZ);

	myPool = tlsf_create_with_pool((void *)0xC0000000, POOLSIZE);

	rnbo.initialize();
	rnbo.prepareToProcess(48000, vectorsize, true);
"""


def fill(template, **subs):
    out = template
    for k, v in subs.items():
        out = out.replace(f"@{k}@", str(v))
    left = re.search(r"@[A-Z_]+@", out)
    if left:
        raise AssertionError(f"template token {left.group(0)} was not substituted")
    return out

