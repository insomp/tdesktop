/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#include <QtCore/QByteArray>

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
		auto error = OPUS_OK;
		_decoder = opus_decoder_create(kRate, 1, &error);
		if (!_decoder
			|| error != OPUS_OK
			|| !openPlayback()
			|| (!_muted && !openCapture())) {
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
				if (_source) {
					alSourceStop(_source);
					alDeleteSources(1, &_source);
				}
				if (_buffers.front()) {
					alDeleteBuffers(kBuffers, _buffers.data());
				}
			});
			alcDestroyContext(_context);
			_context = nullptr;
			_source = 0;
			_buffers.fill(0);
			_next = 0;
		}
		if (_output) {
			alcCloseDevice(_output);
			_output = nullptr;
		}
		if (_decoder) {
			opus_decoder_destroy(_decoder);
			_decoder = nullptr;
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

	void play(const QByteArray &opus) {
		if (!_context || opus.isEmpty() || opus.size() > kPacketLimit) {
			return;
		}
		const auto data = reinterpret_cast<const unsigned char*>(
			opus.constData());
		const auto size = int(opus.size());
		if (opus_packet_get_nb_channels(data) != 1
			|| opus_packet_get_nb_samples(data, size, kRate) != kSamples) {
			return;
		}
		auto samples = Frame();
		if (opus_decode(_decoder, data, size, samples.data(), kSamples, 0)
			!= kSamples) {
			return;
		}
		if (!inContext([&] { enqueue(samples); })) {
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
		return _context && inContext([&] {
			alGenSources(1, &_source);
			alGenBuffers(kBuffers, _buffers.data());
			alSourcei(_source, AL_SOURCE_RELATIVE, AL_TRUE);
			alSourcef(_source, AL_ROLLOFF_FACTOR, 0.f);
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

	void enqueue(const Frame &samples) {
		auto state = ALint(0);
		auto processed = ALint(0);
		auto queued = ALint(0);
		alGetSourcei(_source, AL_BUFFERS_PROCESSED, &processed);
		if (processed > 0) {
			auto done = std::array<ALuint, kBuffers>();
			alSourceUnqueueBuffers(_source, processed, done.data());
		}
		alGetSourcei(_source, AL_BUFFERS_QUEUED, &queued);
		if (queued >= kBuffers) {
			return;
		}
		const auto buffer = _buffers[_next];
		alBufferData(
			buffer,
			AL_FORMAT_MONO16,
			samples.data(),
			kSamples * sizeof(opus_int16),
			kRate);
		alSourceQueueBuffers(_source, 1, &buffer);
		_next = (_next + 1) % kBuffers;
		alGetSourcei(_source, AL_SOURCE_STATE, &state);
		if (state != AL_PLAYING) {
			if (queued > 0) {
				alSourcei(_source, AL_BUFFER, 0);
				alSourceQueueBuffers(_source, 1, &buffer);
			}
			alSourcePlay(_source);
		}
	}

	OpusEncoder *_encoder = nullptr;
	OpusDecoder *_decoder = nullptr;
	ALCdevice *_input = nullptr;
	ALCdevice *_output = nullptr;
	ALCcontext *_context = nullptr;
	SetThread _setThread = nullptr;
	GetThread _getThread = nullptr;
	ALCenum _connected = 0;
	ALuint _source = 0;
	std::array<ALuint, kBuffers> _buffers = {};
	int _next = 0;
	bool _muted = false;
	bool _failed = false;

};

} // namespace Core
