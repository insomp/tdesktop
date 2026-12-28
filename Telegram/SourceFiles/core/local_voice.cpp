/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/

#include "core/local_voice.h"

#include "core/local_camera.h"
#include "core/local_login.h"
#include "core/local_voice_audio.h"

#include <QtCore/QBuffer>
#include <QtCore/QElapsedTimer>
#include <QtCore/QJsonArray>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QMap>
#include <QtCore/QPointer>
#include <QtCore/QRegularExpression>
#include <QtCore/QStringList>
#include <QtCore/QTimer>
#include <QtGui/QImageReader>
#include <QtGui/QPainter>
#include <QtGui/QScreen>
#include <QtGui/QShortcut>
#include <QtNetwork/QLocalSocket>
#include <QtWidgets/QApplication>
#include <QtWidgets/QDialog>
#include <QtWidgets/QGridLayout>
#include <QtWidgets/QHBoxLayout>
#include <QtWidgets/QLabel>
#include <QtWidgets/QPushButton>
#include <QtWidgets/QVBoxLayout>

#include <utility>

namespace Core {
namespace {

constexpr auto kMaxLine = 131072;
constexpr auto kMaxJpeg = 65536;
constexpr auto kMaxOpus = 1275;
constexpr auto kParticipants = 6;

[[nodiscard]] bool IsUsername(const QString &name) {
	static const auto Pattern = QRegularExpression(u"\\A[a-z][a-z0-9_]{3,23}\\z"_q);
	return Pattern.match(name).hasMatch();
}

[[nodiscard]] QImage VideoFrame(const QByteArray &bytes) {
	if (bytes.size() > kMaxJpeg
		|| !bytes.startsWith("\xff\xd8\xff")
		|| !bytes.endsWith("\xff\xd9")) {
		return {};
	}
	auto buffer = QBuffer();
	buffer.setData(bytes);
	if (!buffer.open(QIODevice::ReadOnly)) {
		return {};
	}
	auto reader = QImageReader(&buffer, "jpeg");
	reader.setAutoDetectImageFormat(false);
	reader.setAutoTransform(false);
	const auto size = reader.size();
	if (size.isEmpty() || size.width() > 640 || size.height() > 480) {
		return {};
	}
	const auto frame = reader.read();
	return (frame.size() == size) ? frame : QImage();
}

[[nodiscard]] QString Outcome(const QString &reason) {
	if (reason == u"busy"_q) return u"Already on another call"_q;
	if (reason == u"offline"_q) return u"No one is available to answer"_q;
	if (reason == u"declined"_q) return u"Call declined"_q;
	if (reason == u"answered_elsewhere"_q) return u"Answered on another device"_q;
	if (reason == u"limit"_q) return u"Too many calls. Try again later."_q;
	if (reason == u"timeout"_q) return u"No answer"_q;
	if (reason == u"cancelled"_q) return u"Call cancelled"_q;
	if (reason == u"ended"_q) return u"Call ended"_q;
	if (reason == u"disconnected"_q) return u"Contact disconnected"_q;
	if (reason == u"denied"_q) return u"Sign in again to call"_q;
	if (reason == u"not_group"_q) return u"Calls are available in groups only."_q;
	if (reason == u"group_size"_q) return u"Choose a group with 2 to 6 members."_q;
	if (reason == u"removed"_q) return u"You are no longer in this call."_q;
	if (reason == u"keys"_q) return u"Call key verification failed. Check identity keys before calling again."_q;
	return u"Call unavailable. Try again."_q;
}

enum class Stage { Idle, Placing, Ringing, Incoming, Answering, Live, Ending };

class ParticipantTile final : public QWidget {
public:
	ParticipantTile(QWidget *parent, const QString &username)
	: QWidget(parent)
	, _initial(username.left(1).toUpper())
	, _label((username == LocalChatUsername())
		? u"You · @"_q + username
		: u"@"_q + username)
	, _accent(QColor::fromHsl(150 + int(qHash(username) % 115), 139, 110)) {
		setAccessibleName(_label);
		setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);
	}

	void setFrame(const QImage &image) {
		_frame = image;
		_age.start();
		update();
	}

	void expire() {
		if (!_frame.isNull() && _age.elapsed() > 2500) {
			setFrame({});
		}
	}

protected:
	void paintEvent(QPaintEvent *) override {
		auto p = QPainter(this);
		p.setRenderHint(QPainter::Antialiasing);
		const auto unit = fontMetrics().height();
		const auto gap = unit / 2;
		const auto caption = rect().adjusted(
			gap,
			height() - 2 * unit - gap,
			-gap,
			-gap);
		p.setPen(Qt::NoPen);
		p.setBrush(QColor(23, 49, 71));
		p.drawRoundedRect(rect(), gap, gap);
		if (!_frame.isNull()) {
			const auto fit = _frame.size().scaled(size(), Qt::KeepAspectRatio);
			auto target = QRect(QPoint(), fit);
			target.moveCenter(rect().center());
			p.setRenderHint(QPainter::SmoothPixmapTransform);
			p.drawImage(target, _frame);
		} else {
			const auto area = rect().adjusted(gap, gap, -gap, -2 * unit - gap);
			const auto side = qMin(qMin(area.width(), area.height()), unit * 5);
			if (side > unit) {
				auto avatar = QRect(0, 0, side, side);
				avatar.moveCenter(area.center());
				p.setBrush(_accent);
				p.drawEllipse(avatar);
				auto big = font();
				big.setPixelSize(side / 2);
				big.setBold(true);
				p.setFont(big);
				p.setPen(Qt::white);
				p.drawText(avatar, Qt::AlignCenter, _initial);
				p.setFont(font());
			}
		}
		const auto text = fontMetrics().elidedText(
			_label,
			Qt::ElideRight,
			caption.width() - unit);
		p.setPen(Qt::NoPen);
		p.setBrush(QColor(7, 20, 34, 190));
		p.drawRoundedRect(caption, gap, gap);
		p.setPen(Qt::white);
		p.drawText(caption, Qt::AlignCenter, text);
	}

private:
	QString _initial;
	QString _label;
	QColor _accent;
	QImage _frame;
	QElapsedTimer _age;

};

class VoiceWindow final : public QDialog {
public:
	explicit VoiceWindow(QWidget *parent)
	: QDialog(parent, Qt::Window)
	, _camera(this) {
		setWindowTitle(u"Calls · @%1"_q.arg(LocalChatUsername()));
		const auto unit = fontMetrics().height();
		resize(unit * 36, unit * 30);
		setStyleSheet(QString::fromLatin1(R"CSS(
			QDialog { background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #16334a,stop:1 #102135); }
			QLabel { color: white; background: transparent; font-size: 15px; }
			QLabel#badge { background: #327cab; border-radius: 51px; font-size: 43px; font-weight: bold; }
			QLabel#eyebrow { font-size: 12px; color: #a8d2ef; font-weight: 600; letter-spacing: 2px; }
			QLabel#name { font-size: 21px; font-weight: 600; }
			QLabel#state { color: #cce6f7; font-size: 16px; }
			QLabel#note { color: #b0c4d7; font-size: 13px; }
			QPushButton { color: white; font-size: 14px; font-weight: 600; background: #35506b; border: none; padding: 13px 15px; border-radius: 21px; }
			QPushButton:hover, QPushButton:focus { background: #426887; }
			QPushButton#dial { background: #13805c; }
			QPushButton#dial:hover, QPushButton#dial:focus { background: #179b70; }
			QPushButton#video { background: #227abc; }
			QPushButton#video:hover, QPushButton#video:focus { background: #2f91d9; }
			QPushButton#dial:disabled, QPushButton#video:disabled { background: #39516b; color: #b0c4d7; }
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
		_heading = label(u"eyebrow"_q, {});
		_name = label(u"name"_q, {});
		_name->setWordWrap(true);
		_state = label(u"state"_q, u"Connecting to call service…"_q);
		_state->setWordWrap(true);
		_cameraNotice = label(u"cameraNotice"_q, {});
		_cameraNotice->setWordWrap(true);
		_cameraNotice->setStyleSheet(u"color: #ffd291;"_q);
		_cameraNotice->hide();
		_participants = new QWidget(this);
		_grid = new QGridLayout(_participants);
		_grid->setContentsMargins(0, 0, 0, 0);
		layout->addWidget(_participants, 1);
		layout->addStretch();
		_badge = label(u"badge"_q, u"·"_q);
		_badge->setFixedSize(102, 102);
		layout->setAlignment(_badge, Qt::AlignHCenter);
		_invited = label(u"note"_q, {});
		_invited->setWordWrap(true);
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
			row->addWidget(item);
			return item;
		};
		_dial = button(u"dial"_q);
		_video = button(u"video"_q);
		_mute = button(u"mute"_q);
		_mute->setCheckable(true);
		_cameraButton = button(u"camera"_q);
		_end = button(u"end"_q);
		connect(_dial, &QPushButton::clicked, this, [this] { begin(false); });
		connect(_video, &QPushButton::clicked, this, [this] { begin(true); });
		connect(_cameraButton, &QPushButton::clicked, this, [this] {
			if (_stage == Stage::Live) setCamera(!_cameraOn);
		});
		connect(_end, &QPushButton::clicked, this, [this] { hangUp(); });
		connect(_mute, &QPushButton::clicked, this, [this](bool muted) {
			if (_stage != Stage::Live) return;
			_audio.setMuted(muted);
			controls();
			if (_audio.failed()) audioError();
		});
		const auto shortcut = new QShortcut(QKeySequence(u"Ctrl+Shift+K"_q), parent);
		connect(shortcut, &QShortcut::activated, this, [this] { showTarget(0, {}); });
		connect(qApp, &QCoreApplication::aboutToQuit, this, [this] { hangUp(); });
		connect(&_retry, &QTimer::timeout, this, [this] { openSocket(); });
		_retry.setSingleShot(true);
		connect(&_clock, &QTimer::timeout, this, [this] { tick(); });
		_clock.start(1000);
		connect(&_frames, &QTimer::timeout, this, [this] { capture(); });
		_frames.setTimerType(Qt::PreciseTimer);
		connect(&_videoFrames, &QTimer::timeout, this, [this] { captureVideo(); });
		_videoFrames.setTimerType(Qt::PreciseTimer);
		controls();
		_retry.start(0);
	}

	~VoiceWindow() override {
		if (_socket) _socket->disconnect(this);
		stopMedia();
	}

	void showTarget(int space, const QString &title) {
		if (_stage == Stage::Idle) {
			if (_space != space && _ready) _state->setText(u"Ready to call"_q);
			_space = space;
			_title = title.simplified();
			controls();
		}
		present();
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
		const auto name = _space
			? _title
			: _peer.isEmpty() ? u"Paired contact"_q : u"@"_q + _peer;
		_heading->setText(_space ? u"GROUP CALL"_q : u"DIRECT CALL"_q);
		_name->setText(name);
		_participants->setVisible(live);
		_badge->setVisible(!live);
		_badge->setText((_space ? name : _peer).left(1).toUpper());
		_invited->setVisible(_space && (incoming || _stage == Stage::Ringing));
		_dial->setVisible(idle || incoming);
		_video->setVisible(idle || incoming);
		for (const auto button : { _dial, _video }) {
			button->setEnabled(_ready);
			button->setFocusPolicy(incoming ? Qt::ClickFocus : Qt::StrongFocus);
			if (incoming) button->clearFocus();
		}
		_dial->setText(incoming ? u"Answer with audio"_q : u"Start voice call"_q);
		_video->setText(incoming ? u"Answer with video"_q : u"Start video call"_q);
		_end->setVisible(!idle && _stage != Stage::Ending);
		_end->setText(incoming
			? u"Decline"_q
			: !live ? u"Cancel"_q : _space ? u"Leave call"_q : u"End call"_q);
		_mute->setVisible(live);
		_mute->setText(_mute->isChecked() ? u"Unmute"_q : u"Mute"_q);
		_cameraButton->setVisible(live);
		_cameraButton->setText(_cameraOn
			? u"Turn camera off"_q
			: u"Turn camera on"_q);
		const auto devices = live
			? (_mute->isChecked() ? u"Microphone muted"_q : u"Microphone on"_q)
				+ (_cameraOn ? u" · Camera on\n"_q : u" · Camera off\n"_q)
			: QString();
		_note->setText(devices
			+ u"Call audio and video are encrypted between participants.\n"_q
			+ u"Keys pinned on first use · Headphones recommended"_q);
	}

	void stopMedia() {
		_frames.stop();
		_videoFrames.stop();
		_audio.stop();
		_camera.stop();
		_cameraNotice->hide();
		_cameraOn = _wantCamera = false;
		_mute->setChecked(false);
		for (const auto tile : std::as_const(_tiles)) delete tile;
		_tiles.clear();
	}

	void reset(const QString &status) {
		stopMedia();
		_deviceError.clear();
		_stage = Stage::Idle;
		_id.clear();
		_caller.clear();
		_invited->clear();
		_state->setText(status);
		controls();
	}

	void lost(const QString &reason = {}) {
		if (!_socket) return;
		const auto socket = _socket;
		_socket = nullptr;
		socket->disconnect(this);
		socket->abort();
		socket->deleteLater();
		const auto active = _stage != Stage::Idle;
		_ready = false;
		_failure = reason;
		reset(!reason.isEmpty()
			? reason
			: active
			? u"Call disconnected · Reconnecting…"_q
			: u"Reconnecting to call service…"_q);
		_retry.start(4000);
	}

	bool send(const QJsonObject &data) {
		if (!_socket) return false;
		const auto bytes = QJsonDocument(data).toJson(QJsonDocument::Compact) + '\n';
		if (bytes.size() > kMaxLine
			|| _socket->bytesToWrite() > 2 * kMaxLine
			|| _socket->write(bytes) != bytes.size()) {
			lost();
			return false;
		}
		return true;
	}

	void openSocket() {
		if (_socket) return;
		_seen.start();
		_socket = new QLocalSocket(this);
		_socket->setReadBufferSize(2 * kMaxLine);
		connect(_socket, &QLocalSocket::connected, this, [this] {
			send({ { u"op"_q, u"voice"_q } });
		});
		connect(_socket, &QLocalSocket::disconnected, this, [this] { lost(); });
		connect(_socket, &QLocalSocket::errorOccurred, this, [this] { lost(); });
		connect(_socket, &QLocalSocket::readyRead, this, [this] {
			while (_socket && _socket->canReadLine()) {
				const auto line = _socket->readLine(kMaxLine + 1);
				if (line.size() > kMaxLine || !line.endsWith('\n')) {
					lost();
					return;
				}
				const auto message = QJsonDocument::fromJson(line);
				if (!message.isObject()) {
					lost();
					return;
				}
				receive(message.object());
			}
			if (_socket && _socket->bytesAvailable() >= kMaxLine) lost();
		});
		_socket->connectToServer(qEnvironmentVariable("TDESKTOP_LAB_LOGIN"));
	}

	void begin(bool video) {
		if (!_ready || (_stage != Stage::Idle && _stage != Stage::Incoming)) {
			return;
		}
		const auto dial = _stage == Stage::Idle;
		_wantCamera = video;
		_stage = dial ? Stage::Placing : Stage::Answering;
		_stageTime.start();
		_state->setText(dial ? u"Calling…"_q : u"Connecting…"_q);
		controls();
		if (dial) {
			send({
				{ u"action"_q, u"dial"_q },
				{ u"space"_q, _space },
				{ u"video"_q, video },
			});
		} else {
			send({ { u"action"_q, u"accept"_q }, { u"id"_q, _id } });
		}
	}

	void hangUp() {
		if (_stage == Stage::Idle || _stage == Stage::Ending) return;
		if (_id.isEmpty()) {
			lost();
			return;
		}
		const auto action = (_stage == Stage::Incoming) ? u"decline"_q : u"end"_q;
		_stage = Stage::Ending;
		stopMedia();
		_stageTime.start();
		_state->setText(_deviceError.isEmpty() ? u"Ending call…"_q : _deviceError);
		controls();
		send({ { u"action"_q, action }, { u"id"_q, _id } });
	}

	void roster(const QStringList &members) {
		for (auto i = _tiles.begin(); i != _tiles.end();) {
			_grid->removeWidget(i.value());
			if (members.contains(i.key())) {
				++i;
			} else {
				_audio.remove(i.key());
				delete i.value();
				i = _tiles.erase(i);
			}
		}
		if (_audio.failed()) {
			audioError();
			return;
		}
		auto names = members;
		names.removeAll(LocalChatUsername());
		names.push_back(LocalChatUsername());
		const auto columns = (names.size() > 4) ? 3 : 2;
		for (auto i = 0; i < names.size(); ++i) {
			auto &tile = _tiles[names[i]];
			if (!tile) tile = new ParticipantTile(_participants, names[i]);
			_grid->addWidget(tile, i / columns, i % columns);
			tile->show();
		}
		duration();
	}

	void updateCall(const QJsonObject &data, const QString &event, const QString &id) {
		const auto incoming = event == u"incoming"_q;
		const auto ringing = event == u"ringing"_q;
		const auto connected = event == u"connected"_q;
		if (incoming) {
			if (_stage != Stage::Idle && _stage != Stage::Placing) return;
		} else if (ringing) {
			if (_stage != Stage::Placing) return;
		} else if (id != _id
			|| (connected && _stage != Stage::Ringing && _stage != Stage::Answering)
			|| (!connected && _stage != Stage::Live)) {
			return;
		}
		const auto space = data.value(u"space"_q).toInt(-1);
		const auto title = data.value(u"title"_q).toString().simplified();
		const auto caller = data.value(u"caller"_q).toString();
		const auto video = data.value(u"video"_q);
		const auto list = data.value(u"members"_q).toArray();
		const auto self = LocalChatUsername();
		auto members = QStringList();
		if (list.size() < 2 || list.size() > kParticipants) {
			lost(Outcome(u"group_size"_q));
			return;
		}
		for (const auto &item : list) {
			const auto name = item.toString();
			if (!IsUsername(name) || members.contains(name)) {
				lost();
				return;
			}
			members.push_back(name);
		}
		if (space < 0 || (!incoming && space != _space)
			|| (space && (title.isEmpty() || title.size() > 256))
			|| (!space && (members.size() != 2 || !members.contains(_peer)))
			|| !members.contains(self)
			|| !IsUsername(caller)
			|| !video.isBool()
			|| (incoming && (caller == self || !members.contains(caller)))
			|| (ringing && caller != self)
			|| (!incoming && !ringing && caller != _caller)) {
			lost();
			return;
		}
		_space = space;
		_title = title;
		_id = id;
		_caller = caller;
		if (incoming || ringing) {
			_stage = incoming ? Stage::Incoming : Stage::Ringing;
			_stageTime.start();
			_invited->setText(u"@"_q + members.join(u" · @"_q));
			if (incoming) {
				_wantCamera = false;
				_state->setText((video.toBool()
					? u"Incoming video call"_q
					: u"Incoming voice call"_q)
					+ (_space ? u" from @"_q + caller : QString()));
			} else {
				_state->setText(u"Ringing…"_q);
			}
			controls();
			if (incoming) {
				present(true);
				QApplication::beep();
			}
			return;
		}
		if (connected) {
			_stage = Stage::Live;
			_stageTime.start();
			if (!_audio.start()) {
				audioError();
				return;
			}
			const auto limit = screen()->availableGeometry().size() * 0.85;
			const auto unit = fontMetrics().height();
			resize(size().expandedTo(QSize(unit * 50, unit * 38)).boundedTo(limit));
			_frames.start(10);
		}
		roster(members);
		if (_stage != Stage::Live) return;
		controls();
		if (connected && _wantCamera) {
			_wantCamera = false;
			setCamera(true);
		}
	}

	void receive(const QJsonObject &data) {
		const auto event = data.value(u"event"_q).toString();
		const auto reason = data.value(u"reason"_q).toString();
		const auto id = data.value(u"id"_q).toString();
		if (!_ready) {
			const auto peer = data.value(u"peer"_q).toString();
			if (event != u"ready"_q || !IsUsername(peer) || peer == LocalChatUsername()) {
				lost(event == u"error"_q ? Outcome(reason) : QString());
				return;
			}
			_peer = peer;
			_ready = true;
			_seen.start();
			_ping.start();
			reset(_failure.isEmpty() ? u"Ready to call"_q : _failure);
			_failure.clear();
			return;
		}
		_seen.start();
		if (event == u"pong"_q) return;
		if (event == u"error"_q) {
			if ((_stage == Stage::Incoming || _stage == Stage::Answering)
				&& (reason == u"busy"_q || reason == u"limit"_q)) {
				return;
			}
			if (!_id.isEmpty() || reason == u"denied"_q) lost(Outcome(reason));
			else reset(Outcome(reason));
			return;
		}
		if (id.isEmpty() || id.size() > 64) return;
		if (event == u"incoming"_q
			|| event == u"ringing"_q
			|| event == u"connected"_q
			|| event == u"roster"_q) {
			updateCall(data, event, id);
			return;
		}
		if (id != _id) return;
		if (event == u"ended"_q) {
			const auto message = !_deviceError.isEmpty()
				? _deviceError
				: (_stage == Stage::Incoming && (reason == u"timeout"_q || reason == u"cancelled"_q))
				? u"Missed call"_q
				: Outcome(reason);
			reset(message);
		} else if (_stage == Stage::Live
			&& (event == u"audio"_q || event == u"video"_q)) {
			receiveMedia(data, event == u"video"_q);
		}
	}

	void receiveMedia(const QJsonObject &data, bool video) {
		const auto sender = data.value(u"sender"_q).toString();
		const auto tile = _tiles.value(sender);
		const auto payload = data.value(u"data"_q);
		if (!tile || sender == LocalChatUsername() || !payload.isString()) return;
		const auto encoded = payload.toString().toLatin1();
		if (video && encoded.isEmpty()) {
			tile->setFrame({});
			return;
		}
		const auto limit = video ? kMaxJpeg : kMaxOpus;
		if (encoded.isEmpty() || encoded.size() > 4 * ((limit + 2) / 3)) return;
		const auto bytes = QByteArray::fromBase64(
			encoded,
			QByteArray::AbortOnBase64DecodingErrors);
		if (bytes.isEmpty() || bytes.size() > limit || bytes.toBase64() != encoded) {
			return;
		}
		if (video) {
			const auto frame = VideoFrame(bytes);
			if (!frame.isNull()) tile->setFrame(frame);
		} else {
			_audio.play(sender, bytes);
			if (_audio.failed()) audioError();
		}
	}

	void audioError() {
		_deviceError = u"Check microphone and speaker access before calling again."_q;
		hangUp();
	}

	void cameraError() {
		setCamera(false);
		if (_stage != Stage::Live) return;
		_cameraNotice->setText(
			u"Camera unavailable. Audio is still connected. Check camera access and try again."_q);
		_cameraNotice->show();
	}

	void sendMedia(bool video, const QByteArray &frame) {
		send({
			{ u"action"_q, video ? u"video"_q : u"audio"_q },
			{ u"id"_q, _id },
			{ u"data"_q, QString::fromLatin1(frame.toBase64()) },
		});
	}

	void capture() {
		if (_stage != Stage::Live || !_socket) return;
		const auto frame = _audio.capture();
		if (_audio.failed()) {
			audioError();
			return;
		}
		if (_mute->isChecked() || frame.isEmpty() || _socket->bytesToWrite() > kMaxLine) {
			return;
		}
		sendMedia(false, frame);
	}

	void setCamera(bool enabled) {
		_cameraNotice->hide();
		if (enabled) {
			if (!_camera.start() || _camera.failed()) {
				cameraError();
				return;
			}
			_cameraOn = true;
			_cameraNotice->setText(u"Starting camera…"_q);
			_cameraNotice->show();
			_lastFrame.start();
			_videoFrames.start(100);
		} else {
			const auto notify = _cameraOn;
			_cameraOn = false;
			_videoFrames.stop();
			_camera.stop();
			if (const auto tile = _tiles.value(LocalChatUsername())) {
				tile->setFrame({});
			}
			if (notify) sendMedia(true, {});
		}
		controls();
	}

	void captureVideo() {
		if (_stage != Stage::Live || !_socket || !_cameraOn) return;
		const auto bytes = _camera.capture();
		if (_camera.failed() || (bytes.isEmpty() && _lastFrame.elapsed() > 15000)) {
			cameraError();
			return;
		}
		if (bytes.isEmpty()) return;
		const auto frame = VideoFrame(bytes);
		if (frame.isNull()) {
			cameraError();
			return;
		}
		_lastFrame.start();
		_cameraNotice->hide();
		if (const auto tile = _tiles.value(LocalChatUsername())) {
			tile->setFrame(frame);
		}
		if (_socket->bytesToWrite() <= 2048) sendMedia(true, bytes);
	}

	void duration() {
		const auto seconds = _stageTime.elapsed() / 1000;
		const auto duration = u"%1:%2"_q.arg(seconds / 60, 2, 10, QChar(u'0'))
			.arg(seconds % 60, 2, 10, QChar(u'0'));
		_state->setText((_space
			? u"%1 participants · "_q.arg(_tiles.size())
			: u"Connected · "_q) + duration);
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
			duration();
			for (const auto tile : std::as_const(_tiles)) tile->expire();
		} else if (seconds > ((_stage == Stage::Ringing || _stage == Stage::Incoming) ? 38 : 10)) {
			lost();
		}
	}

	Stage _stage = Stage::Idle;
	bool _ready = false;
	bool _wantCamera = false;
	bool _cameraOn = false;
	int _space = 0;
	QString _id, _peer, _title, _caller, _failure, _deviceError;
	LocalVoiceAudio _audio;
	LocalCamera _camera;
	QLocalSocket *_socket = nullptr;
	QTimer _retry, _frames, _videoFrames, _clock;
	QElapsedTimer _stageTime, _seen, _ping, _lastFrame;
	QWidget *_participants = nullptr;
	QGridLayout *_grid = nullptr;
	QMap<QString, ParticipantTile*> _tiles;
	QLabel *_cameraNotice = nullptr;
	QLabel *_heading = nullptr, *_badge = nullptr, *_name = nullptr;
	QLabel *_state = nullptr, *_invited = nullptr, *_note = nullptr;
	QPushButton *_dial = nullptr, *_video = nullptr, *_mute = nullptr;
	QPushButton *_cameraButton = nullptr, *_end = nullptr;

};

QPointer<VoiceWindow> CurrentVoice;

} // namespace

void SetupLocalVoice(QWidget *parent) {
	if (!CurrentVoice && parent && !LocalChatUsername().isEmpty()) {
		CurrentVoice = new VoiceWindow(parent);
	}
}

void ShowLocalVoice() {
	if (CurrentVoice) CurrentVoice->showTarget(0, {});
}

void ShowLocalGroupCall(int space, const QString &title) {
	if (CurrentVoice && space > 0 && !title.trimmed().isEmpty()) {
		CurrentVoice->showTarget(space, title);
	}
}

} // namespace Core
