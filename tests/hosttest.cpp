#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

namespace RNBO
{
	static const double TimeNow = 0;
}

static std::vector<std::vector<uint8_t>> delivered;

static struct FakeRnbo
{
	void processMidiEvent(double, int, const uint8_t *data, size_t len)
	{
		delivered.push_back(std::vector<uint8_t>(data, data + len));
	}
} rnbo;

static std::vector<uint8_t> transmitted;

static struct FakeTransport
{
	bool rx_active = true;
	bool RxActive() { return rx_active; }
	void FlushRx() {}
	void StartRx(void (*)(uint8_t *, size_t, void *), void *) { rx_active = true; }
	void Tx(uint8_t *b, size_t n) { transmitted.insert(transmitted.end(), b, b + n); }
} midiPort;

#include "generated.inc"

static int pass = 0, fail = 0;

static std::string hex(const uint8_t *p, size_t n)
{
	std::string s;
	char b[8];
	for (size_t i = 0; i < n; i++)
	{
		snprintf(b, sizeof(b), "%02X ", p[i]);
		s += b;
	}
	return s;
}

static std::string show(const std::vector<std::vector<uint8_t>> &v)
{
	std::string s;
	for (auto &m : v)
		s += "[" + hex(m.data(), m.size()) + "] ";
	return s.empty() ? "(none)" : s;
}

static void ok(const char *name, bool cond, const std::string &detail = "")
{
	if (cond)
		pass++;
	else
	{
		fail++;
		printf("  FAIL %s%s%s\n", name, detail.empty() ? "" : ": ", detail.c_str());
	}
}

static void reset()
{
	delivered.clear();
	transmitted.clear();
	midiRxHead = midiRxTail = midiRxLost = 0;
	midiRingHead = midiRingTail = midiDropped = 0;
	midiMsgLen = midiMsgWant = 0;
	midiRunning = 0;
	midiInSysex = midiSysexFits = false;
}

static void feed(std::vector<uint8_t> bytes)
{
	MidiRxCallback(bytes.data(), bytes.size(), nullptr);
	while (midiRxHead != midiRxTail)
		UpdateMidiIn();
}

static void expect(const char *name, std::vector<uint8_t> in,
				   std::vector<std::vector<uint8_t>> want)
{
	reset();
	feed(in);
	bool good = delivered == want;
	ok(name, good,
	   good ? "" : "in " + hex(in.data(), in.size()) + "| want " + show(want)
					   + "| got " + show(delivered));
}

static void same(const char *name, std::vector<uint8_t> in)
{
	expect(name, in, {in});
}

static void assembler()
{
	same("note on", {0x90, 60, 100});
	same("note off", {0x80, 60, 64});
	same("note on with velocity 0 is left alone", {0x90, 60, 0});
	same("control change", {0xB0, 7, 127});
	same("all notes off is just a control change", {0xB0, 123, 0});
	same("poly key pressure", {0xA0, 60, 90});
	same("pitch bend", {0xE0, 0x00, 0x40});
	same("program change is two bytes", {0xC0, 5});
	same("channel pressure is two bytes", {0xD0, 80});

	expect("running status expands",
		   {0x90, 60, 100, 62, 100, 64, 100},
		   {{0x90, 60, 100}, {0x90, 62, 100}, {0x90, 64, 100}});
	expect("running status on a two-byte message",
		   {0xC0, 1, 2, 3},
		   {{0xC0, 1}, {0xC0, 2}, {0xC0, 3}});
	expect("a data byte with no status before it is dropped",
		   {60, 100, 0x90, 62, 100},
		   {{0x90, 62, 100}});

	if (MIDI_IN_CHANNEL < 0)
	{
		same("note on, channel 16", {0x9F, 60, 100});
		expect("an unfinished message is abandoned by the next status byte",
			   {0x90, 60, 0x91, 62, 100},
			   {{0x91, 62, 100}});
	}

	expect("clock between the data bytes of a note on keeps the note",
		   {0x90, 60, 0xF8, 100},
		   {{0xF8}, {0x90, 60, 100}});
	expect("clock after a status byte keeps the channel",
		   {0x90, 0xF8, 60, 100},
		   {{0xF8}, {0x90, 60, 100}});
	expect("start does not cancel running status",
		   {0x90, 60, 100, 0xFA, 62, 100},
		   {{0x90, 60, 100}, {0xFA}, {0x90, 62, 100}});
	if (MIDI_IN_SYSEX)
		expect("a clock in the middle of a sysex keeps the sysex",
			   {0xF0, 0x7D, 0xF8, 0x01, 0xF7},
			   {{0xF8}, {0xF0, 0x7D, 0x01, 0xF7}});
	else
		expect("with sysex off a clock inside one still gets through",
			   {0xF0, 0x7D, 0xF8, 0x01, 0xF7}, {{0xF8}});

	{
		std::vector<std::vector<uint8_t>> want;
		if (MIDI_IN_CLOCK)
			want.push_back({0xF1, 0x10});
		want.push_back({0x90, 60, 100});
		expect("an MTC quarter frame does not truncate the next note on",
			   {0xF1, 0x10, 0x90, 60, 100}, want);
	}
	{
		std::vector<std::vector<uint8_t>> want;
		if (MIDI_IN_CLOCK)
			want.push_back({0xF3, 0x05});
		want.push_back({0xB0, 7, 127});
		expect("a song select does not truncate the next control change",
			   {0xF3, 0x05, 0xB0, 7, 127}, want);
	}
	{
		std::vector<std::vector<uint8_t>> want;
		if (MIDI_IN_CLOCK)
			want.push_back({0xF1, 0x10});
		want.push_back({0x90, 60, 100});
		want.push_back({0x90, 62, 70});
		expect("an MTC quarter frame does not break running status after it",
			   {0xF1, 0x10, 0x90, 60, 100, 62, 70}, want);
	}

	same("timing clock", {0xF8});
	same("start", {0xFA});
	same("continue", {0xFB});
	same("stop", {0xFC});
	same("active sensing", {0xFE});
	same("system reset", {0xFF});

	same("song position pointer", {0xF2, 0x10, 0x20});
	same("MTC quarter frame", {0xF1, 0x23});
	same("song select", {0xF3, 7});
	same("tune request", {0xF6});
	expect("undefined system common is dropped", {0xF4, 0xF5}, {});
	expect("a stray sysex end is dropped", {0xF7}, {});
	expect("system common cancels running status",
		   {0x90, 60, 100, 0xF6, 62, 100},
		   {{0x90, 60, 100}, {0xF6}});

	if (MIDI_IN_SYSEX)
	{
		same("short sysex", {0xF0, 0x7D, 0x01, 0x02, 0xF7});
		same("one-byte sysex body", {0xF0, 0x7D, 0xF7});
		expect("an empty sysex still carries its framing", {0xF0, 0xF7},
			   {{0xF0, 0xF7}});
		expect("a sysex abandoned by a status byte is dropped",
			   {0xF0, 0x7D, 0x01, 0x90, 60, 100},
			   {{0x90, 60, 100}});
		{
			std::vector<uint8_t> big{0xF0};
			for (size_t i = 0; i + 2 < MIDI_IN_MAX; i++)
				big.push_back(i & 0x7F);
			big.push_back(0xF7);
			ok("a sysex that exactly fills the buffer is the full length",
			   big.size() == MIDI_IN_MAX, std::to_string(big.size()));
			same("a sysex that exactly fills the buffer", big);
		}
		{
			std::vector<uint8_t> over{0xF0};
			for (size_t i = 0; i + 1 < MIDI_IN_MAX; i++)
				over.push_back(i & 0x7F);
			over.push_back(0xF7);
			expect("an oversized sysex is dropped whole", over, {});
			reset();
			feed(over);
			feed({0x90, 60, 100});
			ok("the stream recovers after an oversized sysex",
			   delivered.size() == 1
				   && delivered[0] == std::vector<uint8_t>{0x90, 60, 100},
			   show(delivered));
		}
	}
	else
	{
		expect("with sysex off a sysex is dropped", {0xF0, 0x7D, 0x01, 0xF7}, {});
		reset();
		feed({0xF0, 0x7D, 0x01, 0xF7});
		feed({0x90, 60, 100});
		ok("with sysex off the next message still arrives",
		   delivered.size() == 1
			   && delivered[0] == std::vector<uint8_t>{0x90, 60, 100},
		   show(delivered));
		expect("with sysex off, data bytes inside one are not mistaken for a "
			   "message",
			   {0x90, 60, 100, 0xF0, 62, 100, 64, 100, 0xF7},
			   {{0x90, 60, 100}});
	}

	reset();
	feed({0xF8, 0x90, 64});
	feed({120, 0xB0, 1});
	feed({64, 0xF8, 0x80});
	feed({64, 0, 0xC0, 3});
	feed({0xF0, 0x7D, 0x55, 0xF7, 0xFC});
	std::vector<std::vector<uint8_t>> want{
		{0xF8}, {0x90, 64, 120}, {0xB0, 1, 64}, {0xF8}, {0x80, 64, 0},
		{0xC0, 3}};
	if (MIDI_IN_SYSEX)
		want.push_back({0xF0, 0x7D, 0x55, 0xF7});
	want.push_back({0xFC});
	ok("a stream split across blocks assembles the same", delivered == want,
	   show(delivered));

	reset();
	for (int i = 0; i < 400; i++)
		feed({0x90, (uint8_t)(i % 128), 100});
	ok("400 messages across the receive ring wrap", delivered.size() == 400,
	   std::to_string(delivered.size()) + " delivered, " + std::to_string(midiRxLost)
		   + " bytes lost");

	reset();
	{
		std::vector<uint8_t> flood;
		for (int i = 0; i < 400; i++)
			flood.push_back(0x7F);
		MidiRxCallback(flood.data(), flood.size(), nullptr);
		ok("a full receive ring counts what it could not take", midiRxLost > 0,
		   std::to_string(midiRxLost) + " lost");
	}
}

static void outring()
{
	reset();
	{
		uint8_t m[] = {0x90, 60, 100};
		MidiSend(m, 3);
		SendQueuedMidi();
		std::vector<uint8_t> want{0x90, 60, 100};
		if (MIDI_OUT_CHANNEL >= 0)
			want[0] = (uint8_t)(0x90 | MIDI_OUT_CHANNEL);
		ok("one message goes out", transmitted == want,
		   hex(transmitted.data(), transmitted.size()));
		ok("nothing was dropped", midiDropped == 0);
	}

	reset();
	{
		uint8_t clk[] = {0xF8};
		uint8_t sx[] = {0xF0, 0x7D, 0x01, 0xF7};
		MidiSend(clk, 1);
		MidiSend(sx, 4);
		for (int i = 0; i < 8; i++)
			SendQueuedMidi();
		std::vector<uint8_t> want{0xF8, 0xF0, 0x7D, 0x01, 0xF7};
		ok("clock and sysex go out unchanged", transmitted == want,
		   hex(transmitted.data(), transmitted.size()));
	}

	reset();
	{
		std::vector<uint8_t> want;
		for (int i = 0; i < 500; i++)
		{
			uint8_t m[] = {0x90, (uint8_t)(i % 128), 100};
			MidiSend(m, 3);
			want.push_back(MIDI_OUT_CHANNEL >= 0
							   ? (uint8_t)(0x90 | MIDI_OUT_CHANNEL)
							   : 0x90);
			want.push_back((uint8_t)(i % 128));
			want.push_back(100);
			SendQueuedMidi();
		}
		for (int i = 0; i < 16; i++)
			SendQueuedMidi();
		ok("500 messages survive the wrap", transmitted == want,
		   std::to_string(transmitted.size()) + " bytes of "
			   + std::to_string(want.size()));
		ok("none dropped while the reader keeps up", midiDropped == 0);
	}

	reset();
	{
		int queued = 0;
		for (int i = 0; i < 200; i++)
		{
			uint8_t m[] = {0x90, 60, 100};
			uint32_t before = midiDropped;
			MidiSend(m, 3);
			if (midiDropped == before)
				queued++;
		}
		const int fits = (int)(MIDI_RING_BYTES - 1) / 3;
		ok("a full ring takes all but one byte's worth of messages", queued == fits,
		   std::to_string(queued));
		ok("the rest are counted", midiDropped == (uint32_t)(200 - queued));
		for (int i = 0; i < 16; i++)
			SendQueuedMidi();
		ok("only whole messages came out", transmitted.size() == (size_t)queued * 3,
		   std::to_string(transmitted.size()) + " bytes");
		bool aligned = true;
		for (size_t i = 0; i < transmitted.size(); i += 3)
			aligned = aligned && transmitted[i] >= 0x90 && transmitted[i] <= 0x9F;
		ok("no message was cut in half", aligned);
	}

	reset();
	{
		uint8_t m[] = {0x90};
		MidiQueue(m, 0);
		ok("a zero-length message is ignored, not counted",
		   midiDropped == 0 && midiRingHead == midiRingTail);
	}

	reset();
	SendQueuedMidi();
	ok("an empty ring transmits nothing", transmitted.empty());

	struct
	{
		uint8_t status;
		size_t len;
	} lens[] = {{0x80, 3}, {0x90, 3}, {0xA0, 3}, {0xB0, 3}, {0xC0, 2},
				{0xD0, 2}, {0xE0, 3}, {0x9F, 3}, {0xCF, 2}, {0xF1, 2},
				{0xF2, 3}, {0xF3, 2}, {0xF6, 1}, {0xF8, 1}, {0xFC, 1},
				{0xFF, 1}};
	for (auto &c : lens)
	{
		char name[48];
		snprintf(name, sizeof(name), "MidiMessageLength(0x%02X)", c.status);
		ok(name, MidiMessageLength(c.status) == c.len,
		   std::to_string(MidiMessageLength(c.status)) + " not "
			   + std::to_string(c.len));
	}
}

static void filters()
{
	if (MIDI_IN_CHANNEL >= 0)
	{
		uint8_t want = (uint8_t)MIDI_IN_CHANNEL;
		uint8_t other = (uint8_t)((MIDI_IN_CHANNEL + 1) & 0x0F);
		expect("in_channel lets its own channel through",
			   {(uint8_t)(0x90 | want), 60, 100},
			   {{(uint8_t)(0x90 | want), 60, 100}});
		expect("in_channel blocks every other channel",
			   {(uint8_t)(0x90 | other), 60, 100}, {});
		expect("in_channel does not block the clock", {0xF8}, {{0xF8}});
		if (MIDI_IN_SYSEX)
			expect("in_channel does not block sysex", {0xF0, 0x7D, 0xF7},
				   {{0xF0, 0x7D, 0xF7}});
		expect("a blocked message does not break the next one",
			   {(uint8_t)(0x90 | other), 60, 100, (uint8_t)(0x90 | want), 62, 100},
			   {{(uint8_t)(0x90 | want), 62, 100}});
	}
	else
	{
		expect("with no filter every channel gets through",
			   {0x90, 60, 100, 0x95, 61, 100, 0x9F, 62, 100},
			   {{0x90, 60, 100}, {0x95, 61, 100}, {0x9F, 62, 100}});
	}

	reset();
	{
		uint8_t m[] = {0xB2, 7, 100};
		MidiSend(m, 3);
		SendQueuedMidi();
		uint8_t expected = MIDI_OUT_CHANNEL >= 0
							   ? (uint8_t)(0xB0 | MIDI_OUT_CHANNEL)
							   : 0xB2;
		ok("out_channel rewrites only the channel nibble",
		   transmitted.size() == 3 && transmitted[0] == expected
			   && transmitted[1] == 7 && transmitted[2] == 100,
		   hex(transmitted.data(), transmitted.size()));
	}
}

static void listen()
{
	reset();
	midiPort.rx_active = true;
	MidiListen();
	ok("an active receiver is left alone", midiPort.rx_active);
	midiPort.rx_active = false;
	MidiListen();
	ok("a stopped receiver is restarted", midiPort.rx_active);
}

int main()
{
	assembler();
	outring();
	filters();
	listen();
	printf("\nhost: %d/%d checks passed%s\n", pass, pass + fail,
		   fail ? ", FAILED" : "");
	return fail ? 1 : 0;
}
