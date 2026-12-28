/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/

#include "core/local_voice.h"

#include "core/local_login.h"
#include "core/local_voice_audio.h"

#include <QtCore/QElapsedTimer>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QPointer>
#include <QtCore/QRegularExpression>
#include <QtCore/QTimer>
#include <QtGui/QShortcut>
#include <QtNetwork/QLocalSocket>
#include <QtWidgets/QApplication>
#include <QtWidgets/QDialog>
#include <QtWidgets/QHBoxLayout>
#include <QtWidgets/QLabel>
#include <QtWidgets/QPushButton>
#include <QtWidgets/QVBoxLayout>

namespace Core {
namespace {

[[nodiscard]] QString Outcome(const QString &reason) {
	if (reason == u"busy"_q) return u"Already on another call"_q;
	if (reason == u"offline"_q) return u"Contact is offline"_q;
	if (reason == u"declined"_q) return u"Call declined"_q;
	if (reason == u"answered_elsewhere"_q) return u"Answered on another device"_q;
	if (reason == u"limit"_q) return u"Too many calls. Try again later."_q;
	if (reason == u"timeout"_q) return u"No answer"_q;
	if (reason == u"cancelled"_q) return u"Call cancelled"_q;
	if (reason == u"ended"_q) return u"Call ended"_q;
	if (reason == u"disconnected"_q) return u"Contact disconnected"_q;
	if (reason == u"denied"_q) return u"Sign in again to call"_q;
	return u"Voice unavailable. Try again."_q;
}

enum class Stage { Idle, Placing, Ringing, Incoming, Answering, Live, Ending };

class VoiceWindow final : public QDialog {
public:
	explicit VoiceWindow(QWidget *parent)
	: QDialog(parent, Qt::Window) {
		setWindowTitle(u"Voice call · @%1"_q.arg(LocalChatUsername()));
		setFixedSize(416, 484);
		setStyleSheet(QString::fromLatin1(R"CSS(
			QDialog { background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #16334a,stop:1 #102135); }
			QLabel { color: white; background: transparent; font-size: 15px; }
			QLabel#badge { background: #327cab; border-radius: 51px; font-size: 43px; font-weight: bold; }
			QLabel#eyebrow { font-size: 12px; color: #a8d2ef; font-weight: 600; letter-spacing: 2px; }
			QLabel#name { font-size: 21px; font-weight: 600; }
			QLabel#state { color: #cce6f7; font-size: 16px; }
			QLabel#note { color: #b0c4d7; font-size: 13px; }
			QPushButton { color: white; font-size: 15px; font-weight: 600; background: #35506b; border: none; padding: 13px 20px; border-radius: 22px; }
			QPushButton:hover, QPushButton:focus { background: #426887; }
			QPushButton#dial { background: #13805c; }
			QPushButton#dial:hover, QPushButton#dial:focus { background: #179b70; }
			QPushButton#dial:disabled { background: #39516b; color: #b0c4d7; }
			QPushButton#end { background: #c54251; }
			QPushButton#end:hover, QPushButton#end:focus { background: #dc5263; }
			QPushButton:checked { background: white; color: #16334a; }
		)CSS"));
		const auto layout = new QVBoxLayout(this);
		layout->setContentsMargins(26, 30, 26, 26);
		layout->setSpacing(10);
		const auto label = [&](const QString &name, const QString &text) {
			const auto item = new QLabel(this);
			item->setObjectName(name);
			item->setAlignment(Qt::AlignCenter);
			item->setTextFormat(Qt::PlainText);
			item->setText(text);
			layout->addWidget(item);
			return item;
		};
		label(u"eyebrow"_q, u"VOICE CALL"_q);
		layout->addStretch();
		_badge = label(u"badge"_q, u"·"_q);
		_badge->setFixedSize(102, 102);
		layout->setAlignment(_badge, Qt::AlignHCenter);
		layout->addSpacing(8);
		_name = label(u"name"_q, u"Paired contact"_q);
		_state = label(u"state"_q, u"Connecting to voice service…"_q);
		_state->setWordWrap(true);
		layout->addStretch();
		_note = label(u"note"_q, {});
		_note->setWordWrap(true);
		_note->setMinimumHeight(48);
		const auto row = new QHBoxLayout();
		row->setSpacing(12);
		layout->addLayout(row);
		const auto button = [&](const QString &key) {
			const auto item = new QPushButton(this);
			item->setObjectName(key);
			item->setCursor(Qt::PointingHandCursor);
			item->setAutoDefault(false);
			row->addWidget(item, 1);
			return item;
		};
		_dial = button(u"dial"_q);
		_mute = button(u"mute"_q);
		_mute->setCheckable(true);
		_end = button(u"end"_q);
		connect(_dial, &QPushButton::clicked, this, [this] { begin(); });
		connect(_end, &QPushButton::clicked, this, [this] { hangUp(); });
		connect(_mute, &QPushButton::clicked, this, [this](bool muted) {
			if (_stage != Stage::Live) return;
			_audio.setMuted(muted);
			controls();
			if (_audio.failed()) audioError();
		});
		const auto shortcut = new QShortcut(QKeySequence(u"Ctrl+Shift+K"_q), parent);
		connect(shortcut, &QShortcut::activated, this, [this] { present(); });
		connect(&_retry, &QTimer::timeout, this, [this] { openSocket(); });
		_retry.setSingleShot(true);
		connect(&_clock, &QTimer::timeout, this, [this] { tick(); });
		_clock.start(1000);
		connect(&_frames, &QTimer::timeout, this, [this] { capture(); });
		_frames.setTimerType(Qt::PreciseTimer);
		controls();
		_retry.start(0);
	}

	void present(bool incoming = false) {
		setAttribute(Qt::WA_ShowWithoutActivating, incoming);
		if (isMinimized()) showNormal();
		show();
		raise();
		if (!incoming) activateWindow();
		else QApplication::alert(this, 30000);
	}

protected:
	void reject() override {
		hangUp();
		QDialog::reject();
	}

private:
	void controls() {
		const auto live = _stage == Stage::Live;
		const auto incoming = _stage == Stage::Incoming;
		const auto idle = _stage == Stage::Idle;
		const auto muted = _mute->isChecked();
		_dial->setVisible(idle || incoming);
		_dial->setEnabled(_ready);
		_dial->setText(incoming ? u"Answer"_q : u"Start voice call"_q);
		_dial->setFocusPolicy(incoming ? Qt::ClickFocus : Qt::StrongFocus);
		if (incoming) _dial->clearFocus();
		_end->setVisible(!idle && _stage != Stage::Ending);
		_end->setText(incoming ? u"Decline"_q : live ? u"End call"_q : u"Cancel"_q);
		_mute->setVisible(live);
		_mute->setText(muted ? u"Unmute"_q : u"Mute"_q);
		_note->setText(live
			? (muted ? u"Microphone muted"_q : u"Microphone on · Headphones recommended"_q)
			: u"Audio goes through your private server.\nCalls are not end-to-end encrypted."_q);
	}

	void reset(const QString &status) {
		_frames.stop();
		_audio.stop();
		_mute->setChecked(false);
		_failedAudio = false;
		_stage = Stage::Idle;
		_id.clear();
		_state->setText(status);
		controls();
	}

	void lost() {
		if (!_socket) return;
		const auto socket = _socket;
		_socket = nullptr;
		socket->disconnect();
		socket->abort();
		socket->deleteLater();
		const auto active = _stage != Stage::Idle;
		_ready = false;
		reset(active ? u"Call disconnected · Reconnecting…"_q : u"Reconnecting to voice service…"_q);
		_retry.start(4000);
	}

	bool send(const QJsonObject &data) {
		if (!_socket) return false;
		const auto bytes = QJsonDocument(data).toJson(QJsonDocument::Compact) + '\n';
		if (_socket->bytesToWrite() > 32768 || _socket->write(bytes) != bytes.size()) {
			lost();
			return false;
		}
		return true;
	}

	void openSocket() {
		if (_socket) return;
		_seen.start();
		_socket = new QLocalSocket(this);
		_socket->setReadBufferSize(65536);
		connect(_socket, &QLocalSocket::connected, this, [this] {
			send({ { u"op"_q, u"voice"_q } });
		});
		connect(_socket, &QLocalSocket::disconnected, this, [this] { lost(); });
		connect(_socket, &QLocalSocket::errorOccurred, this, [this] { lost(); });
		connect(_socket, &QLocalSocket::readyRead, this, [this] {
			while (_socket && _socket->canReadLine()) {
				const auto line = _socket->readLine(4097);
				if (line.size() > 4096 || !line.endsWith('\n')) {
					lost();
					return;
				}
				receive(QJsonDocument::fromJson(line).object());
			}
			if (_socket && _socket->bytesAvailable() >= 4096) lost();
		});
		_socket->connectToServer(qEnvironmentVariable("TDESKTOP_LAB_LOGIN"));
	}

	void begin() {
		if (!_ready) return;
		if (_stage == Stage::Idle) {
			_stage = Stage::Placing;
			_state->setText(u"Calling…"_q);
			send({ { u"action"_q, u"dial"_q } });
		} else if (_stage == Stage::Incoming) {
			_stage = Stage::Answering;
			_state->setText(u"Connecting…"_q);
			send({ { u"action"_q, u"accept"_q }, { u"id"_q, _id } });
		}
		_stageTime.start();
		controls();
	}

	void hangUp() {
		if (_stage == Stage::Idle || _stage == Stage::Ending) return;
		if (_id.isEmpty()) {
			lost();
			return;
		}
		_frames.stop();
		_audio.stop();
		const auto action = (_stage == Stage::Incoming) ? u"decline"_q : u"end"_q;
		_stage = Stage::Ending;
		_stageTime.start();
		_state->setText(u"Ending call…"_q);
		controls();
		send({ { u"action"_q, action }, { u"id"_q, _id } });
	}

	void receive(const QJsonObject &data) {
		const auto event = data.value(u"event"_q).toString();
		const auto reason = data.value(u"reason"_q).toString();
		const auto id = data.value(u"id"_q).toString();
		if (!_ready) {
			const auto peer = data.value(u"peer"_q).toString();
			static const auto Name = QRegularExpression(u"\\A[a-z][a-z0-9_]{3,23}\\z"_q);
			if (event != u"ready"_q || !Name.match(peer).hasMatch() || peer == LocalChatUsername()) {
				lost();
				return;
			}
			_badge->setText(peer.left(1).toUpper());
			_name->setText(u"@"_q + peer);
			_ready = true;
			_seen.start();
			_ping.start();
			reset(u"Ready to call"_q);
			return;
		}
		_seen.start();
		if (event == u"pong"_q) return;
		if (event == u"error"_q) {
			if ((_stage == Stage::Incoming || _stage == Stage::Answering)
				&& (reason == u"busy"_q || reason == u"limit"_q)) {
				return;
			}
			if (_stage == Stage::Live || reason == u"denied"_q) lost();
			else reset(Outcome(reason));
			return;
		}
		if (id.isEmpty() || id.size() > 64) return;
		if (event == u"incoming"_q && (_stage == Stage::Idle || _stage == Stage::Placing)) {
			_id = id;
			_stage = Stage::Incoming;
			_stageTime.start();
			_state->setText(u"Incoming voice call"_q);
			controls();
			present(true);
			QApplication::beep();
			return;
		}
		if (event == u"ringing"_q && _stage == Stage::Placing) {
			_id = id;
			_stage = Stage::Ringing;
			_stageTime.start();
			_state->setText(u"Ringing…"_q);
			return;
		}
		if (id != _id) return;
		if (event == u"ended"_q) {
			const auto message = _failedAudio
				? u"Check microphone and speaker access before calling again."_q
				: (_stage == Stage::Incoming && (reason == u"timeout"_q || reason == u"cancelled"_q))
				? u"Missed call"_q
				: Outcome(reason);
			reset(message);
		} else if (event == u"connected"_q
				&& (_stage == Stage::Ringing || _stage == Stage::Answering)) {
			_stage = Stage::Live;
			_stageTime.start();
			if (!_audio.start()) {
				audioError();
				return;
			}
			_state->setText(u"Connected · 00:00"_q);
			controls();
			_frames.start(10);
		} else if (event == u"audio"_q && _stage == Stage::Live) {
			const auto bytes = QByteArray::fromBase64(
				data.value(u"data"_q).toString().toLatin1(),
				QByteArray::AbortOnBase64DecodingErrors);
			if (!bytes.isEmpty() && bytes.size() <= 1275) _audio.play(bytes);
			if (_audio.failed()) audioError();
		}
	}

	void audioError() {
		_failedAudio = true;
		hangUp();
		_state->setText(u"Could not open the microphone or speakers."_q);
	}

	void capture() {
		if (_stage != Stage::Live || !_socket) return;
		const auto frame = _audio.capture();
		if (_audio.failed()) {
			audioError();
			return;
		}
		if (_mute->isChecked() || frame.isEmpty() || _socket->bytesToWrite() > 2048) return;
		send({
			{ u"action"_q, u"audio"_q },
			{ u"id"_q, _id },
			{ u"data"_q, QString::fromLatin1(frame.toBase64()) },
		});
	}

	void tick() {
		if (!_socket) return;
		if (_seen.elapsed() > 24000) {
			lost();
			return;
		}
		if (!_ready) return;
		if (_ping.elapsed() >= 8000) {
			_ping.start();
			if (!send({ { u"action"_q, u"ping"_q } })) return;
		}
		if (_stage == Stage::Idle) return;
		const auto seconds = _stageTime.elapsed() / 1000;
		if (_stage == Stage::Live) {
			const auto duration = u"%1:%2"_q.arg(seconds / 60, 2, 10, QChar(u'0'))
				.arg(seconds % 60, 2, 10, QChar(u'0'));
			_state->setText(u"Connected · "_q + duration);
		} else if (seconds > ((_stage == Stage::Ringing || _stage == Stage::Incoming) ? 38 : 10)) {
			lost();
		}
	}

	Stage _stage = Stage::Idle;
	bool _ready = false;
	bool _failedAudio = false;
	QString _id;
	LocalVoiceAudio _audio;
	QLocalSocket *_socket = nullptr;
	QTimer _retry, _frames, _clock;
	QElapsedTimer _stageTime, _seen, _ping;
	QLabel *_badge = nullptr, *_name = nullptr, *_state = nullptr, *_note = nullptr;
	QPushButton *_dial = nullptr, *_mute = nullptr, *_end = nullptr;
};

QPointer<VoiceWindow> CurrentVoice;

} // namespace

void SetupLocalVoice(QWidget *parent) {
	if (!CurrentVoice && parent && !LocalChatUsername().isEmpty()) {
		CurrentVoice = new VoiceWindow(parent);
	}
}

void ShowLocalVoice() {
	if (CurrentVoice) CurrentVoice->present();
}

} // namespace Core
