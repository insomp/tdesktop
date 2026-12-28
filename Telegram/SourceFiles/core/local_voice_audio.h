/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#include <QtCore/QByteArray>
#include <QtCore/QString>

#include <al.h>
#include <alc.h>
#include <opus.h>

#include <algorithm>
#include <array>

namespace Core {

class LocalVoiceAudio final {
public:
	LocalVoiceAudio() = default;
	LocalVoiceAudio(const LocalVoiceAudio &) = delete;
	LocalVoiceAudio &operator=(const LocalVoiceAudio &) = delete;

	~LocalVoiceAudio() {
		stop();
	}

	[[nodiscard]] bool start() {
		if (_context) {
			return true;
		}
		_failed = false;
		if (!openPlayback() || (!_muted && !openCapture())) {
			fail();
			return false;
		}
		return true;
	}

	void stop() {
		closeCapture();
		_muted = false;
		if (_context) {
			inContext([&] {
				for (auto &stream : _streams) {
					if (stream.source) {
						alSourceStop(stream.source);
						alDeleteSources(1, &stream.source);
					}
					if (stream.buffers.front()) {
						alDeleteBuffers(kBuffers, stream.buffers.data());
					}
				}
			});
			alcDestroyContext(_context);
			_context = nullptr;
		}
		if (_output) {
			alcCloseDevice(_output);
			_output = nullptr;
		}
		for (auto &stream : _streams) {
			if (stream.decoder) {
				opus_decoder_destroy(stream.decoder);
			}
			stream = Stream();
		}
	}

	void setMuted(bool muted) {
		if (_muted == muted) {
			return;
		}
		_muted = muted;
		if (_muted) {
			closeCapture();
		} else if (_context && !openCapture()) {
			fail();
		}
	}

	[[nodiscard]] QByteArray capture() {
		if (!_context) {
			return {};
		}
		if (!connected(_output) || (_input && !connected(_input))) {
			fail();
			return {};
		}
		if (!_input) {
			return {};
		}
		auto available = ALCint(0);
		alcGetIntegerv(_input, ALC_CAPTURE_SAMPLES, 1, &available);
		if (alcGetError(_input) != ALC_NO_ERROR) {
			fail();
			return {};
		}
		if (available < kSamples) {
			return {};
		}

		// After a stalled event loop, send the newest whole frame.
		const auto count = (available >= 3 * kSamples)
			? std::min<int>(available, kCaptureCapacity)
			: kSamples;
		auto samples = std::array<opus_int16, kCaptureCapacity>();
		alcCaptureSamples(_input, samples.data(), count);
		if (alcGetError(_input) != ALC_NO_ERROR) {
			fail();
			return {};
		}
		if (available > kCaptureCapacity) {
			return {};
		}
		auto packet = QByteArray(kPacketLimit, Qt::Uninitialized);
		const auto size = opus_encode(
			_encoder,
			samples.data() + (count - kSamples),
			kSamples,
			reinterpret_cast<unsigned char*>(packet.data()),
			kPacketLimit);
		if (size <= 0 || size > kPacketLimit) {
			fail();
			return {};
		}
		packet.resize(size);
		return packet;
	}

	void remove(const QString &sender) {
		if (!_context || sender.isEmpty()) {
			return;
		}
		for (auto &stream : _streams) {
			if (stream.sender != sender) {
				continue;
			}
			const auto stopped = inContext([&] {
				alSourceStop(stream.source);
				alSourcei(stream.source, AL_BUFFER, 0);
			});
			if (!stopped || opus_decoder_ctl(stream.decoder, OPUS_RESET_STATE) != OPUS_OK) {
				fail();
				return;
			}
			stream.sender.clear();
			stream.next = 0;
			return;
		}
	}

	void play(const QString &sender, const QByteArray &opus) {
		if (!_context || sender.isEmpty() || opus.isEmpty() || opus.size() > kPacketLimit) {
			return;
		}
		const auto data = reinterpret_cast<const unsigned char*>(
			opus.constData());
		const auto size = int(opus.size());
		if (opus_packet_get_nb_channels(data) != 1
			|| opus_packet_get_nb_samples(data, size, kRate) != kSamples) {
			return;
		}
		const auto stream = findStream(sender);
		if (!stream) {
			return;
		}
		auto samples = Frame();
		const auto count = opus_decode(
			stream->decoder,
			data,
			size,
			samples.data(),
			kSamples,
			0);
		if (count != kSamples) {
			return;
		}
		if (!inContext([&] { enqueue(*stream, samples); })) {
			fail();
		}
	}

	[[nodiscard]] bool failed() const {
		return _failed;
	}

private:
	static constexpr auto kRate = 16000;
	static constexpr auto kSamples = kRate / 50;
	static constexpr auto kPacketLimit = 1275;
	static constexpr auto kCaptureCapacity = 6 * kSamples;
	static constexpr auto kBuffers = 5;
	using Frame = std::array<opus_int16, kSamples>;
	using SetThread = ALCboolean (ALC_APIENTRY *)(ALCcontext*);
	using GetThread = ALCcontext *(ALC_APIENTRY *)();

	struct Stream {
		QString sender;
		OpusDecoder *decoder = nullptr;
		ALuint source = 0;
		std::array<ALuint, kBuffers> buffers = {};
		int next = 0;
	};

	[[nodiscard]] Stream *findStream(const QString &sender) {
		auto empty = static_cast<Stream*>(nullptr);
		for (auto &stream : _streams) {
			if (stream.sender == sender) {
				return &stream;
			} else if (stream.sender.isEmpty()) {
				empty = &stream;
			}
		}
		if (empty) {
			empty->sender = sender;
		}
		return empty;
	}

	void fail() {
		_failed = true;
		stop();
	}

	[[nodiscard]] bool openCapture() {
		auto error = OPUS_OK;
		_encoder = opus_encoder_create(kRate, 1, OPUS_APPLICATION_VOIP, &error);
		if (!_encoder
			|| error != OPUS_OK
			|| opus_encoder_ctl(_encoder, OPUS_SET_BITRATE(24000)) != OPUS_OK
			|| opus_encoder_ctl(_encoder, OPUS_SET_COMPLEXITY(5)) != OPUS_OK) {
			return false;
		}
		_input = alcCaptureOpenDevice(
			nullptr,
			kRate,
			AL_FORMAT_MONO16,
			kCaptureCapacity);
		if (!_input) {
			return false;
		}
		alcCaptureStart(_input);
		return alcGetError(_input) == ALC_NO_ERROR;
	}

	void closeCapture() {
		if (_input) {
			alcCaptureStop(_input);
			alcCaptureCloseDevice(_input);
			_input = nullptr;
		}
		if (_encoder) {
			opus_encoder_destroy(_encoder);
			_encoder = nullptr;
		}
	}

	[[nodiscard]] bool connected(ALCdevice *device) const {
		if (!_connected) {
			return true;
		}
		auto value = ALCint(0);
		alcGetIntegerv(device, _connected, 1, &value);
		return alcGetError(device) == ALC_NO_ERROR && value == ALC_TRUE;
	}

	[[nodiscard]] bool openPlayback() {
		_output = alcOpenDevice(nullptr);
		if (!_output
			|| !alcIsExtensionPresent(_output, "ALC_EXT_thread_local_context")) {
			return false;
		}
		_setThread = reinterpret_cast<SetThread>(
			alcGetProcAddress(_output, "alcSetThreadContext"));
		_getThread = reinterpret_cast<GetThread>(
			alcGetProcAddress(_output, "alcGetThreadContext"));
		if (!_setThread || !_getThread) {
			return false;
		}
		_connected = alcIsExtensionPresent(_output, "ALC_EXT_disconnect")
			? alcGetEnumValue(_output, "ALC_CONNECTED")
			: 0;
		_context = alcCreateContext(_output, nullptr);
		if (!_context) {
			return false;
		}
		for (auto &stream : _streams) {
			auto error = OPUS_OK;
			stream.decoder = opus_decoder_create(kRate, 1, &error);
			if (!stream.decoder || error != OPUS_OK) {
				return false;
			}
		}
		return inContext([&] {
			for (auto &stream : _streams) {
				alGenSources(1, &stream.source);
				alGenBuffers(kBuffers, stream.buffers.data());
				alSourcei(stream.source, AL_SOURCE_RELATIVE, AL_TRUE);
				alSourcef(stream.source, AL_ROLLOFF_FACTOR, 0.f);
			}
		});
	}

	template <typename Action>
	bool inContext(Action action) {
		// Desktop's media player owns the process-wide OpenAL context.
		const auto previous = _getThread();
		if (!_setThread(_context)) {
			return false;
		}
		action();
		const auto ok = (alGetError() == AL_NO_ERROR);
		if (!_setThread(previous)) {
			_setThread(nullptr);
			return false;
		}
		return ok;
	}

	void enqueue(Stream &stream, const Frame &samples) {
		const auto source = stream.source;
		auto state = ALint(0);
		auto processed = ALint(0);
		auto queued = ALint(0);
		alGetSourcei(source, AL_BUFFERS_PROCESSED, &processed);
		if (processed > 0) {
			auto done = std::array<ALuint, kBuffers>();
			alSourceUnqueueBuffers(source, processed, done.data());
		}
		alGetSourcei(source, AL_BUFFERS_QUEUED, &queued);
		if (queued >= kBuffers) {
			return;
		}
		const auto buffer = stream.buffers[stream.next];
		alBufferData(
			buffer,
			AL_FORMAT_MONO16,
			samples.data(),
			kSamples * sizeof(opus_int16),
			kRate);
		alSourceQueueBuffers(source, 1, &buffer);
		stream.next = (stream.next + 1) % kBuffers;
		alGetSourcei(source, AL_SOURCE_STATE, &state);
		if (state != AL_PLAYING) {
			if (queued > 0) {
				alSourcei(source, AL_BUFFER, 0);
				alSourceQueueBuffers(source, 1, &buffer);
			}
			alSourcePlay(source);
		}
	}

	OpusEncoder *_encoder = nullptr;
	std::array<Stream, 5> _streams = {};
	ALCdevice *_input = nullptr;
	ALCdevice *_output = nullptr;
	ALCcontext *_context = nullptr;
	SetThread _setThread = nullptr;
	GetThread _getThread = nullptr;
	ALCenum _connected = 0;
	bool _muted = false;
	bool _failed = false;

};

} // namespace Core
