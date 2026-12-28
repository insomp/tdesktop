/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#ifdef TDESKTOP_LOCAL_LAB
#include "mtproto/core_types.h"

#include <QtCore/QThread>

#include <atomic>
#include <functional>
#include <map>
#include <memory>
#endif

namespace MTP::LocalLab {

#ifdef TDESKTOP_LOCAL_LAB

[[nodiscard]] constexpr bool Enabled() {
	return true;
}

[[nodiscard]] int Actor();

class Transport final : public QObject {
public:
	explicit Transport(int actor);
	~Transport() override;

	void send(
		mtpRequestId id,
		mtpBuffer words,
		std::function<void(mtpBuffer)> done);
	void cancel(mtpRequestId id);

private:
	class Worker;
	struct Pending {
		std::shared_ptr<std::atomic<bool>> cancelled;
		std::function<void(mtpBuffer)> done;
	};

	QThread _thread;
	Worker *const _worker;
	std::map<mtpRequestId, Pending> _pending;

};

#else

[[nodiscard]] constexpr bool Enabled() {
	return false;
}

[[nodiscard]] constexpr int Actor() {
	return 0;
}

#endif

} // namespace MTP::LocalLab
