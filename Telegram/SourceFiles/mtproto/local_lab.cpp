/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "mtproto/local_lab.h"

#include "mtproto/independent_backend.h"
#include "scheme.h"

#include <QtCore/QFileInfo>
#include <QtCore/QProcess>

namespace MTP::LocalLab {
namespace {

constexpr auto kTimeout = 3000;

[[nodiscard]] mtpBuffer Failure(const char *type) {
	auto result = mtpBuffer();
	MTPRpcError(MTP_rpc_error(
		MTP_int(400),
		MTP_bytes(QByteArray(type)))).write(result);
	return result;
}

} // namespace

int Actor() {
	static const auto value = qEnvironmentVariableIntValue("TDESKTOP_LAB_ACTOR");
	return (value == 101 || value == 202) ? value : 0;
}

class Transport::Worker final : public QObject {
public:
	explicit Worker(int actor) : _actor(actor) {
	}
	~Worker() override {
		stop();
	}

	[[nodiscard]] mtpBuffer exchange(const mtpBuffer &words) {
		if (!_process || _process->state() != QProcess::Running) {
			stop();
			if (!_retry.hasExpired() || !start()) {
				return Failure("LOCAL_BACKEND_UNAVAILABLE");
			}
		}
		auto reply = _backend->exchange(_actor, words, kTimeout);
		if (!_backend->ready()) {
			stop();
			return Failure("LOCAL_BACKEND_UNAVAILABLE");
		} else if (reply.isEmpty()) {
			return Failure("LOCAL_REQUEST_REJECTED");
		}
		return reply;
	}

private:
	[[nodiscard]] bool start() {
		if ((_actor != 101 && _actor != 202)
			|| !_python.isAbsolute() || !_python.isFile()
			|| !_bridge.isAbsolute() || !_bridge.isFile()
			|| !_target.isAbsolute()) {
			return false;
		}
		_process = std::make_unique<QProcess>();
		_process->setStandardErrorFile(QProcess::nullDevice());
		_process->start(_python.filePath(), {
			u"-B"_q,
			u"-u"_q,
			_bridge.filePath(),
			_useSocket ? u"--socket"_q : u"--database"_q,
			_target.filePath(),
			u"--actor"_q,
			QString::number(_actor),
		});
		if (!_process->waitForStarted(kTimeout)) {
			stop();
			_retry = QDeadlineTimer(1000);
			return false;
		}
		_backend = std::make_unique<IndependentBackend>(*_process);
		return true;
	}

	void stop() {
		_backend.reset();
		if (_process && _process->state() != QProcess::NotRunning) {
			_process->closeWriteChannel();
			if (!_process->waitForFinished(150)) {
				_process->kill();
				_process->waitForFinished(500);
			}
		}
		_process.reset();
	}

	const int _actor;
	const QFileInfo _python{ qEnvironmentVariable("TDESKTOP_LAB_PYTHON") };
	const QFileInfo _bridge{ qEnvironmentVariable("TDESKTOP_LAB_BRIDGE") };
	const bool _useSocket = !qEnvironmentVariableIsEmpty("TDESKTOP_LAB_SOCKET");
	const QFileInfo _target{ qEnvironmentVariable(
		_useSocket ? "TDESKTOP_LAB_SOCKET" : "TDESKTOP_LAB_DB") };
	std::unique_ptr<QProcess> _process;
	std::unique_ptr<IndependentBackend> _backend;
	QDeadlineTimer _retry;

};

Transport::Transport(int actor)
: _worker(new Worker(actor)) {
	_worker->moveToThread(&_thread);
	connect(&_thread, &QThread::finished, _worker, &QObject::deleteLater);
	_thread.start();
}

Transport::~Transport() {
	_thread.requestInterruption();
	_thread.quit();
	_thread.wait();
}

void Transport::send(
		mtpRequestId id,
		mtpBuffer words,
		std::function<void(mtpBuffer)> done) {
	cancel(id);
	const auto cancelled = std::make_shared<std::atomic<bool>>(false);
	_pending.emplace(id, Pending{ cancelled, std::move(done) });
	QMetaObject::invokeMethod(_worker, [
		this,
		id,
		cancelled,
		words = std::move(words)
	] {
		if (cancelled->load() || _thread.isInterruptionRequested()) {
			return;
		}
		auto reply = _worker->exchange(words);
		QMetaObject::invokeMethod(this, [
			this,
			id,
			cancelled,
			reply = std::move(reply)
		]() mutable {
			if (cancelled->load()) {
				return;
			}
			auto item = _pending.extract(id);
			if (!item.empty() && item.mapped().done) {
				item.mapped().done(std::move(reply));
			}
		}, Qt::QueuedConnection);
	}, Qt::QueuedConnection);
}

void Transport::cancel(mtpRequestId id) {
	auto item = _pending.extract(id);
	if (!item.empty()) {
		item.mapped().cancelled->store(true);
	}
}

} // namespace MTP::LocalLab
