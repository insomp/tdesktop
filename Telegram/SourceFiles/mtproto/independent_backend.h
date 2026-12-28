/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#include "mtproto/core_types.h"

#include <QtCore/QDeadlineTimer>
#include <QtCore/QIODevice>

#include <cstring>
#include <optional>

namespace MTP {

class IndependentBackend final {
public:
	explicit IndependentBackend(QIODevice &pipe) : _pipe(pipe) {
	}

	template <typename Request>
	[[nodiscard]] std::optional<typename Request::ResponseType> call(
			int actor,
			const Request &request) {
		static_assert(tl::is_boxed_v<Request>);
		static_assert(Q_BYTE_ORDER == Q_LITTLE_ENDIAN);
		if (!_ready) {
			return std::nullopt;
		}
		auto words = mtpBuffer();
		request.write(words);
		const auto bytes = QByteArray::fromRawData(
			reinterpret_cast<const char*>(words.constData()),
			words.size() * sizeof(mtpPrime));
		const auto frame = QByteArray::number(actor) + ' ' + bytes.toHex() + '\n';
		if (frame.size() > kMaxRequest) {
			return std::nullopt;
		}

		// A late response after a timeout must never answer the next request.
		_ready = false;
		const auto deadline = QDeadlineTimer(10000);
		if (_pipe.write(frame) != frame.size()) {
			return std::nullopt;
		}
		while (!_pipe.canReadLine()) {
			if (_pipe.bytesAvailable() > kMaxReply
				|| deadline.hasExpired()
				|| !_pipe.waitForReadyRead(int(deadline.remainingTime()))) {
				return std::nullopt;
			}
		}
		const auto line = _pipe.readLine(kMaxReply);
		if (!line.endsWith('\n')) {
			return std::nullopt;
		} else if (line.startsWith("ERR ")) {
			_ready = true;
			return std::nullopt;
		} else if (!line.startsWith("OK ")) {
			return std::nullopt;
		}
		const auto hex = line.mid(3, line.size() - 4);
		const auto payload = QByteArray::fromHex(hex);
		if (payload.isEmpty()
			|| payload.size() % sizeof(mtpPrime)
			|| payload.toHex() != hex) {
			return std::nullopt;
		}
		words.resize(payload.size() / sizeof(mtpPrime));
		std::memcpy(words.data(), payload.constData(), payload.size());
		auto result = typename Request::ResponseType();
		auto from = words.constData();
		const auto end = from + words.size();
		if (!result.read(from, end) || from != end) {
			return std::nullopt;
		}
		_ready = true;
		return result;
	}

private:
	static constexpr auto kMaxRequest = 65536;
	static constexpr auto kMaxReply = 4 * 1024 * 1024;

	QIODevice &_pipe;
	bool _ready = true;

};

} // namespace MTP
