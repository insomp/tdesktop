/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "core/local_spaces.h"

#include "core/local_login.h"
#include "core/local_media.h"
#include "core/local_voice.h"
#include <QtWidgets/QComboBox>

#include <QtCore/QDateTime>
#include <QtCore/QJsonArray>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QMap>
#include <QtCore/QPointer>
#include <QtCore/QTimer>
#include <QtCore/QUuid>
#include <QtGui/QClipboard>
#include <QtGui/QKeyEvent>
#include <QtGui/QShortcut>
#include <QtNetwork/QLocalSocket>
#include <QtWidgets/QApplication>
#include <QtWidgets/QDialog>
#include <QtWidgets/QInputDialog>
#include <QtWidgets/QLabel>
#include <QtWidgets/QLineEdit>
#include <QtWidgets/QListWidget>
#include <QtWidgets/QMenu>
#include <QtWidgets/QMessageBox>
#include <QtWidgets/QPlainTextEdit>
#include <QtWidgets/QPushButton>
#include <QtWidgets/QScrollArea>
#include <QtWidgets/QScrollBar>
#include <QtCore/QSignalBlocker>
#include <QtWidgets/QFrame>
#include <QtWidgets/QVBoxLayout>

#include <functional>

namespace Core {
namespace {

using Object = QJsonObject;
using Callback = std::function<void(const Object&)>;

[[nodiscard]] QString Nonce() {
	return QUuid::createUuid().toString(QUuid::WithoutBraces);
}

[[nodiscard]] QString SocketPath() {
	return qEnvironmentVariable("TDESKTOP_LAB_LOGIN");
}

void Request(QWidget *parent, const Object &command, Callback done) {
	const auto socket = new QLocalSocket(parent);
	const auto timer = new QTimer(socket);
	socket->setReadBufferSize(2 * 1024 * 1024 + 1);
	const auto finish = [=](Object result) {
		if (!timer->isActive()) {
			return;
		}
		timer->stop();
		socket->disconnect();
		socket->abort();
		socket->deleteLater();
		if (result.isEmpty()) {
			result.insert(u"error"_q, u"unavailable"_q);
		}
		done(result);
	};
	QObject::connect(socket, &QLocalSocket::connected, socket, [=] {
		const auto data = Object{
			{ u"op"_q, u"spaces"_q },
			{ u"command"_q, QString::fromUtf8(QJsonDocument(command).toJson(QJsonDocument::Compact)) },
		};
		socket->write(QJsonDocument(data).toJson(QJsonDocument::Compact) + '\n');
	});
	QObject::connect(socket, &QLocalSocket::readyRead, socket, [=] {
		if (socket->canReadLine()) {
			finish(QJsonDocument::fromJson(socket->readLine()).object());
		}
	});
	QObject::connect(socket, &QLocalSocket::errorOccurred, socket, [=] { finish({}); });
	QObject::connect(timer, &QTimer::timeout, socket, [=] { finish({}); });
	timer->start(40000);
	socket->connectToServer(SocketPath());
}

[[nodiscard]] QString FailureText(const QString &code) {
	if (code == u"invalid_invite"_q) return u"This code is invalid, expired or already used."_q;
	if (code == u"already_member"_q) return u"You already belong to this conversation."_q;
	if (code == u"denied"_q) return u"You no longer have access to this conversation."_q;
	if (code == u"read_only"_q) return u"Only the channel owner can publish."_q;
	if (code == u"owner_required"_q) return u"The owner must stay in this conversation."_q;
	if (code == u"limit"_q) return u"A storage or activity limit has been reached."_q;
	if (code == u"invalid_image"_q) return u"This photo could not be shared. Try a smaller photo."_q;
	if (code == u"invalid"_q) return u"Check the name or message and try again."_q;
	if (code == u"keys"_q) return u"Encryption keys could not be verified. Check contact identities."_q;
	if (code == u"conflict"_q) return u"Refresh the conversation before sending again."_q;
	if (code == u"not_found"_q) return u"This item is no longer available."_q;
	return u"Connection interrupted. Check your connection and try again."_q;
}

[[nodiscard]] QLabel *Label(const QString &text, const QString &style = {}) {
	const auto result = new QLabel(text);
	result->setTextFormat(Qt::PlainText);
	if (!style.isEmpty()) result->setStyleSheet(style);
	return result;
}

template <typename CallbackType>
QPushButton *Button(const QString &text, CallbackType callback) {
	const auto button = new QPushButton(text);
	button->setAutoDefault(false);
	button->setCursor(Qt::PointingHandCursor);
	QObject::connect(button, &QPushButton::clicked, button, callback);
	return button;
}

[[nodiscard]] QString Styles() {
	return QString::fromLatin1(R"CSS(
		QDialog, QWidget#sidebar, QWidget#bar { background: white; }
		QWidget#sidebar { border-right: 1px solid #dae4eb; }
		QLabel, QListWidget, QLineEdit, QPushButton, QPlainTextEdit, QMenu {
			font-size: 14px; color: #172a3a;
		}
		QPushButton {
			background: transparent; color: #166eaa; font-weight: 600;
			border: none; border-radius: 8px; padding: 9px 12px;
		}
		QPushButton:hover, QPushButton:focus { background: #e6f3fc; }
		QPushButton:checked { color: white; background: #186fa5; }
		QPushButton#primary { color: white; background: #197fc1; }
		QPushButton#primary:hover { background: #146da7; }
		QPushButton:disabled, QPushButton#primary:disabled { background: #c9d8e3; color: #536977; }
		QListWidget { background: white; border: none; outline: none; }
		QListWidget::item { padding: 12px 13px; border-bottom: 1px solid #edf2f5; }
		QListWidget::item:selected { background: #227eb7; color: white; }
		QListWidget::item:!selected:hover { background: #eff6fa; }
		QLineEdit, QPlainTextEdit {
			background: #f4f7fa; border: 1px solid #e0e9ef; border-radius: 10px;
			padding: 7px; selection-background-color: #328ecc;
		}
		QLineEdit:focus, QPlainTextEdit:focus { border-color: #50a4d8; }
		QScrollArea, QWidget#paper { background: #e3efe9; border: none; }
		QWidget#out { background: #d1f6cd; border-radius: 13px; }
		QWidget#in { background: white; border-radius: 13px; }
		QMenu { background: white; border: 1px solid #dae4eb; padding: 6px; }
		QMenu::item { padding: 9px 18px; }
		QMenu::item:selected { background: #e7f3fb; }
	)CSS");
}

class SpacesWindow final : public QDialog {
public:
	explicit SpacesWindow(QWidget *parent)
	: QDialog(parent, Qt::Window)
	, _user(LocalChatUsername()) {
		setWindowTitle(u"Groups and channels · @%1"_q.arg(_user));
		setMinimumSize(700, 465);
		resize(934, 666);
		setStyleSheet(Styles());
		const auto layout = new QHBoxLayout(this);
		layout->setContentsMargins(0, 0, 0, 0);
		layout->setSpacing(0);
		const auto side = new QWidget(this);
		side->setObjectName(u"sidebar"_q);
		side->setFixedWidth(264);
		layout->addWidget(side);
		const auto left = new QVBoxLayout(side);
		left->setContentsMargins(0, 18, 0, 12);
		left->addWidget(Label(u"Groups and channels"_q, u"font-size: 18px; font-weight: 600; padding-left: 15px;"_q));
		left->addWidget(Label(u"@%1"_q.arg(_user), u"color: #57768a; padding-left: 15px;"_q));
		_list = new QListWidget(side);
		_list->setHorizontalScrollBarPolicy(Qt::ScrollBarAlwaysOff);
		left->addWidget(_list, 1);
		connect(_list, &QListWidget::currentItemChanged, this, [=, this](QListWidgetItem *item) {
			if (item) select(item->data(Qt::UserRole).toInt());
		});
		const auto tools = new QHBoxLayout();
		tools->setContentsMargins(12, 0, 12, 0);
		_new = Button(u"+ New"_q, [=, this] {
			auto menu = QMenu(this);
			const auto group = menu.addAction(u"New group"_q);
			const auto channel = menu.addAction(u"New channel"_q);
			const auto chosen = menu.exec(_new->mapToGlobal(QPoint(0, 0)));
			if (chosen == group || chosen == channel) create(chosen == channel);
		});
		_new->setObjectName(u"primary"_q);
		tools->addWidget(_new, 1);
		tools->addWidget(Button(u"Join with code"_q, [=, this] { join(); }));
		left->addLayout(tools);

		const auto right = new QVBoxLayout();
		right->setSpacing(0);
		layout->addLayout(right, 1);
		const auto header = new QHBoxLayout();
		header->setContentsMargins(18, 12, 12, 12);
		const auto names = new QVBoxLayout();
		_title = Label(u"Your conversations"_q, u"font-size: 17px; font-weight: 600;"_q);
		_detail = Label(u""_q, u"font-size: 13px; color: #547287;"_q);
		_title->setSizePolicy(QSizePolicy::Ignored, QSizePolicy::Preferred);
		_detail->setSizePolicy(QSizePolicy::Ignored, QSizePolicy::Preferred);
		names->addWidget(_title);
		names->addWidget(_detail);
		header->addLayout(names, 1);
		_call = Button(u"Call"_q, [this] { ShowLocalGroupCall(_id, _title->text()); });
		header->addWidget(_call);
		_invite = Button(u"Invite"_q, [=, this] { invite(); });
		_options = Button(u"Manage"_q, [=, this] { manage(); });
		header->addWidget(_invite);
		header->addWidget(_options);
		header->addWidget(Button(u"Refresh"_q, [=, this] { refresh(true); }));
		right->addLayout(header);
		_filters = new QWidget(this);
		const auto search = new QHBoxLayout(_filters);
		search->setContentsMargins(14, 0, 12, 10);
		_find = new QLineEdit(_filters);
		_find->setPlaceholderText(u"Search messages"_q);
		_find->setClearButtonEnabled(true);
		_find->setMaxLength(128);
		search->addWidget(_find, 1);
		search->addWidget(Button(u"Find"_q, [this] { applyFilter(); }));
		_saved = Button(u"Saved"_q, [this] { applyFilter(); });
		_saved->setCheckable(true);
		_saved->setToolTip(u"Show my bookmarks in this conversation"_q);
		search->addWidget(_saved);
		search->addWidget(Button(u"All"_q, [this] {
			const auto block = QSignalBlocker(_find);
			_find->clear();
			_saved->setChecked(false);
			applyFilter();
		}));
		right->addWidget(_filters);
		connect(_find, &QLineEdit::returnPressed, this, [this] { applyFilter(); });
		connect(_find, &QLineEdit::textChanged, this, [this](const QString &text) {
			if (!_switching && text.isEmpty() && !_query.isEmpty()) applyFilter();
		});
		const auto find = new QShortcut(QKeySequence::Find, this);
		connect(find, &QShortcut::activated, this, [this] {
			_find->setFocus();
			_find->selectAll();
		});
		_status = Label(u""_q, u"padding: 7px 16px; color: #874515; background: #fff0de;"_q);
		_status->setWordWrap(true);
		_status->hide();
		right->addWidget(_status);
		_scroll = new QScrollArea(this);
		_scroll->setWidgetResizable(true);
		_scroll->setHorizontalScrollBarPolicy(Qt::ScrollBarAlwaysOff);
		right->addWidget(_scroll, 1);
		_composer = new QWidget(this);
		_composer->setObjectName(u"bar"_q);
		const auto bottom = new QVBoxLayout(_composer);
		bottom->setContentsMargins(12, 8, 12, 8);
		_photo = new QLabel(_composer);
		_remove = Button(u"Remove photo"_q, [=, this] { setPhoto({}); });
		const auto preview = new QHBoxLayout();
		preview->addWidget(_photo);
		preview->addWidget(_remove);
		preview->addStretch();
		bottom->addLayout(preview);
		const auto row = new QHBoxLayout();
		row->addWidget(Button(u"Photo"_q, [=, this] {
			const auto id = _id;
			const auto bytes = LocalMedia::Choose(this);
			if (id == _id && !bytes.isEmpty()) setPhoto(bytes);
		}));
		_text = new QPlainTextEdit(_composer);
		_text->setFixedHeight(56);
		_text->installEventFilter(this);
		row->addWidget(_text, 1);
		_send = Button(u"Send"_q, [=, this] { sendPost(); });
		_send->setObjectName(u"primary"_q);
		row->addWidget(_send);
		bottom->addLayout(row);
		right->addWidget(_composer);
		_readOnly = Label(u"Only the channel owner can publish."_q, u"padding: 16px; color: #57768a;"_q);
		_readOnly->setAlignment(Qt::AlignCenter);
		right->addWidget(_readOnly);
		connect(_text, &QPlainTextEdit::textChanged, this, [=, this] { _nonce.clear(); });
		setupNotices(parent);
		updateControls();
		render(true);
		connect(&_fallback, &QTimer::timeout, this, [=, this] { refresh(); });
		_fallback.start(15000);
		connect(&_seenTimer, &QTimer::timeout, this, [=, this] { markRead(); });
		_seenTimer.start(850);
		QTimer::singleShot(0, this, [=, this] { listen(); refresh(); });
	}

	void openAction(SpaceAction action) {
		if (isMinimized()) showNormal();
		show();
		raise();
		activateWindow();
		refresh(true);
		if (action == SpaceAction::Join) join();
		if (action == SpaceAction::Group) create(false);
		if (action == SpaceAction::Channel) create(true);
	}

	void fingerprints(int id) {
		Request(this, {
			{ u"action"_q, u"identities"_q },
			{ u"id"_q, id },
		}, [=, this](const Object &result) {
			const auto entries = result.value(u"fingerprints"_q).toObject();
			const auto parent = id ? static_cast<QWidget*>(this) : parentWidget();
			if (!entries.contains(_user) || (id && _id != id)) {
				QMessageBox::warning(parent, u"Encryption keys"_q,
					u"Could not verify these keys. Check access and contact identities before sending."_q);
				return;
			}
			auto box = QDialog(parent);
			box.setStyleSheet(Styles());
			box.setWindowTitle(u"Encryption keys · @%1"_q.arg(_user));
			box.setFixedWidth(540);
			const auto layout = new QVBoxLayout(&box);
			layout->setContentsMargins(24, 22, 24, 20);
			layout->setSpacing(14);
			layout->addWidget(Label(u"Verify encryption keys"_q, u"font-size: 21px; font-weight: 600;"_q));
			const auto hint = Label(u"Keys are remembered on first contact. Compare fingerprints in person or over another trusted channel. Stop if they differ."_q);
			hint->setWordWrap(true);
			layout->addWidget(hint);
			const auto names = new QComboBox(&box);
			names->addItem(u"@%1 (you)"_q.arg(_user), _user);
			for (const auto &name : entries.keys()) {
				if (name != _user) names->addItem(u"@"_q + name, name);
			}
			layout->addWidget(names);
			const auto code = Label({}, u"font-family: monospace; font-size: 16px; padding: 14px; background: #eff6fb;"_q);
			code->setTextInteractionFlags(Qt::TextSelectableByMouse);
			layout->addWidget(code);
			const auto check = new QLineEdit(&box);
			check->setPlaceholderText(u"Paste a fingerprint to compare"_q);
			check->setMaxLength(120);
			layout->addWidget(check);
			const auto match = Label({});
			layout->addWidget(match);
			const auto current = [=] { return entries.value(names->currentData().toString()).toString(); };
			const auto display = [=] {
				auto value = current();
				for (auto i = 56; i > 0; i -= 8) value.insert(i, i == 32 ? u'\n' : u' ');
				code->setText(value);
				check->clear();
				match->clear();
			};
			connect(names, &QComboBox::currentIndexChanged, &box, display);
			connect(check, &QLineEdit::textChanged, &box, [=](QString value) {
				value = value.simplified().remove(u' ').toUpper();
				const auto same = value == current();
				match->setStyleSheet(same ? u"color: #177448;"_q : u"color: #b23d37;"_q);
				match->setText(value.isEmpty() ? QString() : same
					? u"Fingerprints match"_q : u"Fingerprints differ"_q);
			});
			display();
			const auto row = new QHBoxLayout();
			row->addWidget(Button(u"Copy fingerprint"_q, [=] {
				QGuiApplication::clipboard()->setText(current());
			}));
			row->addStretch();
			row->addWidget(Button(u"Done"_q, [&box] { box.accept(); }));
			layout->addLayout(row);
			box.exec();
		});
	}

protected:
	bool eventFilter(QObject *object, QEvent *event) override {
		if (object == _text && event->type() == QEvent::KeyPress) {
			const auto key = static_cast<QKeyEvent*>(event);
			if ((key->key() == Qt::Key_Return || key->key() == Qt::Key_Enter)
				&& !key->modifiers()) {
				sendPost();
				return true;
			}
		}
		return QDialog::eventFilter(object, event);
	}

private:


	void setupNotices(QWidget *parent) {
		const auto shortcut = new QShortcut(QKeySequence(u"Ctrl+Shift+G"_q), parent);
		connect(shortcut, &QShortcut::activated, this, [=, this] { openAction(SpaceAction::Open); });
		_banner = new QPushButton(parent);
		_banner->setStyleSheet(u"padding: 10px 16px; background: #17689d; color: white; border: none; border-radius: 10px; font-weight: bold;"_q);
		_banner->setCursor(Qt::PointingHandCursor);
		_banner->hide();
		connect(_banner, &QPushButton::clicked, this, [=, this] {
			_banner->hide();
			if (!_sending && _spaces.contains(_noticeId)) _wanted = _noticeId;
			openAction(SpaceAction::Open);
		});
		_hideBanner.setSingleShot(true);
		connect(&_hideBanner, &QTimer::timeout, _banner, &QWidget::hide);
	}

	void notify(int id, bool channel) {
		_noticeId = id;
		const auto parent = parentWidget();
		_banner->setText(channel ? u"New channel post  ·  Open"_q : u"New group message  ·  Open"_q);
		_banner->adjustSize();
		_banner->move(qMax(8, parent->width() - _banner->width() - 20), 56);
		_banner->raise();
		_banner->show();
		_hideBanner.start(7000);
		QApplication::alert(parent, 7000);
	}

	void listen() {
		const auto socket = new QLocalSocket(this);
		const auto reconnect = [=, this] {
			socket->disconnect();
			socket->abort();
			socket->deleteLater();
			QTimer::singleShot(3000, this, [=, this] { listen(); });
		};
		connect(socket, &QLocalSocket::disconnected, this, reconnect);
		connect(socket, &QLocalSocket::errorOccurred, this, reconnect);
		connect(socket, &QLocalSocket::connected, this, [=, this] {
			socket->write("{\"op\":\"space_watch\"}\n");
			refresh();
		});
		connect(socket, &QLocalSocket::readyRead, this, [=, this] {
			socket->readAll();
			refresh();
		});
		socket->connectToServer(SocketPath());
	}

	void status(const QString &text) {
		_status->setText(text);
		_status->setVisible(!text.isEmpty());
	}

	bool failed(const Object &result) {
		const auto error = result.value(u"error"_q).toString();
		if (error.isEmpty()) return false;
		status(FailureText(error));
		if (error == u"denied"_q) refresh();
		return true;
	}

	[[nodiscard]] bool atBottom() const {
		const auto bar = _scroll->verticalScrollBar();
		return bar->maximum() - bar->value() <= 24;
	}

	[[nodiscard]] bool viewing() const {
		return !filtering() && isVisible() && isActiveWindow() && !isMinimized() && atBottom();
	}

	[[nodiscard]] QString description(const Object &space) const {
		const auto count = space.value(u"count"_q).toInt();
		const auto channel = space.value(u"kind"_q).toString() == u"channel"_q;
		return (channel ? u"Channel"_q : u"Group"_q)
			+ (count == 1 ? u" · 1 member"_q : u" · %1 members"_q.arg(count))
			+ (space.value(u"muted"_q).toBool() ? u" · Muted"_q : QString());
	}

	void refresh(bool force = false) {
		if (force) status({});
		_force = _force || force;
		if (_refreshing) {
			_again = true;
			return;
		}
		_refreshing = true;
		Request(this, { { u"action"_q, u"list"_q } }, [=, this](const Object &result) {
			_refreshing = false;
			if (!result.contains(u"spaces"_q)) {
				status(FailureText(result.value(u"error"_q).toString()));
				_offline = true;
			} else {
				if (_offline) status({});
				_offline = false;
				populate(result.value(u"spaces"_q).toArray());
				_force = false;
			}
			if (_again) {
				_again = false;
				refresh();
			}
		});
	}

	void populate(const QJsonArray &rows) {
		const auto block = QSignalBlocker(_list);
		const auto previous = _spaces;
		const auto scroll = _list->verticalScrollBar()->value();
		_list->clear();
		_spaces.clear();
		auto notified = false;
		for (const auto &row : rows) {
			const auto space = row.toObject();
			const auto id = space.value(u"id"_q).toInt();
			const auto unread = space.value(u"unread"_q).toInt();
			_spaces.insert(id, space);
			auto title = space.value(u"title"_q).toString();
			if (unread) title = u"(%1) "_q.arg(unread) + title;
			const auto item = new QListWidgetItem(title + u"\n"_q + description(space), _list);
			item->setData(Qt::UserRole, id);
			if (!notified && unread && previous.contains(id)
				&& space.value(u"last"_q).toInt() > previous.value(id).value(u"last"_q).toInt()
				&& space.value(u"sender"_q).toString() != _user
				&& !space.value(u"muted"_q).toBool()
				&& (id != _id || !viewing())) {
				notify(id, space.value(u"kind"_q).toString() == u"channel"_q);
				notified = true;
			}
		}
		for (const auto id : previous.keys()) {
			if (!_spaces.contains(id)) _drafts.remove(id);
		}
		if (!_spaces.contains(_noticeId)) _banner->hide();
		auto next = _spaces.contains(_id) ? _id : 0;
		if (!_sending && _spaces.contains(_wanted)) {
			next = _wanted;
			_wanted = 0;
		}
		if (!next && !_id && isVisible() && !_spaces.isEmpty()) {
			next = _list->item(0)->data(Qt::UserRole).toInt();
		}
		_list->verticalScrollBar()->setValue(scroll);
		for (auto i = 0; i < _list->count(); ++i) {
			if (_list->item(i)->data(Qt::UserRole).toInt() == next) {
				_list->setCurrentRow(i);
				break;
			}
		}
		if (next != _id) {
			select(next);
		} else {
			updateControls();
			const auto last = _spaces.value(_id).value(u"last"_q).toInt();
			if (_id && isVisible() && (_force || (!filtering() && last > _latest))) {
				history();
			}
		}
	}

	void select(int id) {
		if (id == _id) return;
		if (_spaces.contains(_id)) _drafts[_id] = { _text->toPlainText(), _image, _nonce };
		_id = id;
		_switching = true;
		_find->clear();
		_saved->setChecked(false);
		_query.clear();
		_savedOnly = _switching = false;
		_latest = 0;
		++_epoch;
		_posts.clear();
		_more = _loading = _reload = false;
		const auto draft = _drafts.take(_id);
		_text->setPlainText(draft.text);
		setPhoto(draft.image);
		_nonce = draft.nonce;
		status({});
		updateControls();
		render(true);
		if (_id) history();
	}

	void updateControls() {
		const auto space = _spaces.value(_id);
		const auto owner = _id && space.value(u"owner"_q).toString() == _user;
		const auto channel = space.value(u"kind"_q).toString() == u"channel"_q;
		_title->setText(_id ? space.value(u"title"_q).toString() : u"Your conversations"_q);
		_detail->setText(_id ? description(space) + (owner ? u" · Owner"_q : QString()) : u"Private invitations only"_q);
		_call->setVisible(_id && !channel);
		_invite->setVisible(owner);
		_options->setVisible(_id != 0);
		_filters->setVisible(_id != 0);
		_filters->setEnabled(!_sending);
		_composer->setVisible(_id && !filtering() && (!channel || owner));
		_composer->setEnabled(!_sending);
		_readOnly->setVisible(filtering() || (channel && !owner));
		_readOnly->setText(filtering()
			? u"Filtered history · Choose All to return to the conversation."_q
			: u"Only the channel owner can publish."_q);
		_text->setPlaceholderText(channel ? u"Write a channel post…"_q : u"Write a message…"_q);
		_send->setText(channel ? u"Publish"_q : u"Send"_q);
		_photo->setVisible(!_image.isEmpty());
		_remove->setVisible(!_image.isEmpty());
		_list->setEnabled(!_sending);
		_options->setEnabled(!_sending);
	}

	[[nodiscard]] bool filtering() const {
		return _savedOnly || !_query.isEmpty();
	}

	void applyFilter() {
		if (!_id || _sending) return;
		_query = _find->text().trimmed();
		_savedOnly = _saved->isChecked();
		++_epoch;
		_posts.clear();
		_more = _loading = _reload = _jump = false;
		updateControls();
		status({});
		history();
		render(true);
	}

	void bookmark(int mid, bool saved) {
		const auto epoch = _epoch;
		Request(this, {
			{ u"action"_q, u"bookmark"_q },
			{ u"id"_q, _id },
			{ u"post"_q, mid },
			{ u"saved"_q, saved },
		}, [=, this](const Object &result) {
			if (epoch != _epoch || failed(result) || !_posts.contains(mid)) return;
			if (_savedOnly && !saved) {
				_posts.remove(mid);
				if (_posts.isEmpty() && _more) {
					applyFilter();
					return;
				}
			} else {
				_posts[mid].insert(u"saved"_q, saved);
			}
			render(false);
		});
	}

	void history(int before = 0) {
		if (_loading) {
			_reload = true;
			return;
		}
		_loading = true;
		const auto epoch = _epoch;
		auto command = Object{
			{ u"action"_q, filtering() ? u"search"_q : u"history"_q },
			{ u"id"_q, _id },
			{ u"before"_q, before },
		};
		if (filtering()) {
			command.insert(u"query"_q, _query);
			command.insert(u"saved"_q, _savedOnly);
		}
		const auto latest = _spaces.value(_id).value(u"last"_q).toInt();
		Request(this, command, [=, this](const Object &result) {
			if (epoch != _epoch) return;
			_loading = false;
			if (failed(result)) {
				if (_posts.isEmpty() && filtering()) render(true);
				return;
			}
			if (!before) _latest = latest;
			const auto rows = result.value(u"posts"_q).toArray();
			const auto more = result.value(u"more"_q).toBool();
			const auto first = rows.isEmpty() ? 0 : rows.first().toObject().value(u"id"_q).toInt();
			const auto gap = !before && !_posts.isEmpty() && (filtering() || first > _posts.lastKey());
			if (gap) _posts.clear();
			const auto bottom = !before && (_posts.isEmpty() || atBottom() || _jump);
			if (!before) _jump = false;
			if (before || _posts.isEmpty() || first <= _posts.firstKey()) _more = more;
			const auto old = _posts;
			for (const auto &row : rows) {
				const auto post = row.toObject();
				_posts.insert(post.value(u"id"_q).toInt(), post);
			}
			if (gap || _posts.isEmpty() || _posts != old || bottom) render(bottom, before != 0);
			if (_reload) {
				_reload = false;
				history();
			}
		});
	}

	void render(bool bottom, bool prepend = false) {
		const auto bar = _scroll->verticalScrollBar();
		const auto value = bar->value();
		const auto maximum = bar->maximum();
		const auto page = new QWidget();
		page->setObjectName(u"paper"_q);
		const auto column = new QVBoxLayout(page);
		column->setContentsMargins(14, 14, 14, 14);
		column->setSpacing(8);
		column->addStretch();
		if (_more && !_posts.isEmpty()) {
			const auto older = Button(u"Earlier messages"_q, [=, this] { history(_posts.firstKey()); });
			column->addWidget(older, 0, Qt::AlignHCenter);
		}
		if (_posts.isEmpty()) {
			const auto hint = !_id
				? u"Choose a conversation, create one or join with a code."_q
				: filtering()
				? (_loading ? u"Searching…"_q : u"No matching messages."_q)
				: (_spaces.value(_id).value(u"last"_q).toInt()
					? u"Loading messages…"_q
					: u"No messages yet."_q);
			const auto empty = Label(hint, u"color: #406653; padding: 16px; font-size: 15px;"_q);
			empty->setWordWrap(true);
			empty->setAlignment(Qt::AlignCenter);
			column->addWidget(empty);
			column->addStretch();
		}
		for (const auto &post : _posts) {
			const auto sender = post.value(u"sender"_q).toString();
			const auto own = sender == _user;
			const auto date = QDateTime::fromSecsSinceEpoch(post.value(u"date"_q).toInteger());
			const auto bubble = new QWidget(page);
			bubble->setObjectName(own ? u"out"_q : u"in"_q);
			bubble->setAttribute(Qt::WA_StyledBackground);
			bubble->setMaximumWidth(qBound(295, width() - 370, 540));
			const auto content = new QVBoxLayout(bubble);
			content->setContentsMargins(13, 9, 13, 10);
			const auto author = u"@%1   ·   %2"_q.arg(sender, date.toString(u"dd MMM  HH:mm"_q));
			const auto head = new QHBoxLayout();
			head->addWidget(Label(author, u"font-size: 12px; color: #286786; font-weight: 600;"_q), 1);
			const auto marked = post.value(u"saved"_q).toBool();
			const auto postId = post.value(u"id"_q).toInt();
			const auto star = Button(marked ? u"★"_q : u"☆"_q, [=, this] {
				bookmark(postId, !marked);
			});
			const auto caption = marked ? u"Remove bookmark"_q : u"Save bookmark"_q;
			star->setToolTip(caption);
			star->setAccessibleName(caption);
			star->setStyleSheet(marked
				? u"font-size: 18px; padding: 1px 5px; color: #a96305;"_q
				: u"font-size: 18px; padding: 1px 5px; color: #4e7687;"_q);
			head->addWidget(star);
			content->addLayout(head);
			if (post.value(u"image"_q).toBool()) {
				const auto mid = post.value(u"id"_q).toInt();
				const auto epoch = _epoch;
				const auto view = Button(u"View photo"_q, [=, this] {
					Request(this, {
						{ u"action"_q, u"image"_q },
						{ u"id"_q, _id },
						{ u"post"_q, mid },
					}, [=, this](const Object &result) {
						if (epoch != _epoch || failed(result) || !isVisible()) return;
						LocalMedia::View(this, result.value(u"image"_q).toString().toLatin1());
					});
				});
				content->addWidget(view);
			}
			const auto text = post.value(u"text"_q).toString();
			if (!text.isEmpty()) {
				const auto body = Label(text);
				body->setWordWrap(true);
				body->setTextInteractionFlags(Qt::TextSelectableByMouse);
				content->addWidget(body);
			}
			column->addWidget(bubble, 0, own ? Qt::AlignRight : Qt::AlignLeft);
		}
		_scroll->setWidget(page);
		QTimer::singleShot(0, page, [=] {
			if (bottom) bar->setValue(bar->maximum());
			else bar->setValue(value + (prepend ? bar->maximum() - maximum : 0));
		});
	}

	void markRead() {
		if (_reading || _posts.isEmpty() || !viewing()) return;
		const auto space = _spaces.value(_id);
		const auto through = _posts.lastKey();
		if (!space.value(u"unread"_q).toInt() || through != space.value(u"last"_q).toInt()) return;
		_reading = true;
		Request(this, {
			{ u"action"_q, u"read"_q },
			{ u"id"_q, _id },
			{ u"through"_q, through },
		}, [=, this](const Object &result) {
			_reading = false;
			if (result.value(u"ok"_q).toBool()) refresh();
		});
	}

	void setPhoto(const QByteArray &image) {
		_image = image;
		_nonce.clear();
		if (image.isEmpty()) _photo->clear();
		else _photo->setPixmap(LocalMedia::Thumbnail(image, 110, 78));
		_photo->setVisible(!image.isEmpty());
		_remove->setVisible(!image.isEmpty());
	}

	void sendPost(QJsonArray approved = {}) {
		if (_sending || !_id || !_composer->isVisible()) return;
		const auto text = _text->toPlainText().trimmed();
		if (text.isEmpty() && _image.isEmpty()) return;
		if (text.toUcs4().size() > 4096) {
			status(u"Shorten your message to 4,096 characters or fewer."_q);
			return;
		}
		if (_nonce.isEmpty()) _nonce = Nonce();
		_sending = true;
		status({});
		updateControls();
		const auto epoch = _epoch;
		Request(this, {
			{ u"action"_q, u"post"_q },
			{ u"approved"_q, approved },
			{ u"id"_q, _id },
			{ u"nonce"_q, _nonce },
			{ u"text"_q, text },
			{ u"image"_q, QString::fromLatin1(_image) },
		}, [=, this](const Object &result) {
			_sending = false;
			updateControls();
			if (epoch != _epoch) return;
			_text->setFocus();
			if (failed(result)) return;
			if (result.contains(u"confirm"_q)) {
				const auto audience = result.value(u"confirm"_q).toArray();
				auto names = QStringList();
				for (const auto &item : audience) {
					const auto name = item.toString();
					if (name != _user) names.push_back(u"@"_q + name);
				}
				const auto nonce = _nonce;
				auto dialog = QMessageBox(QMessageBox::Question, u"Confirm recipients"_q,
					u"Send encrypted posts to these members until the list changes?"_q,
					QMessageBox::Yes | QMessageBox::No, this);
				dialog.setDefaultButton(QMessageBox::No);
				dialog.setTextFormat(Qt::PlainText);
				dialog.setInformativeText(names.mid(0, 8).join(u", "_q)
					+ (names.size() > 8 ? u" and %1 more. See details for all recipients."_q.arg(names.size() - 8) : QString()));
				if (names.size() > 8) dialog.setDetailedText(names.join(u"\n"_q));
				if (dialog.exec() == QMessageBox::Yes && epoch == _epoch && nonce == _nonce) {
					sendPost(audience);
				}
				return;
			}
			_text->clear();
			setPhoto({});
			_jump = true;
			refresh(true);
		});
	}


	void enter(const Object &command) {
		status({});
		Request(this, command, [=, this](const Object &result) {
			if (failed(result)) return;
			_wanted = result.value(u"id"_q).toInt();
			refresh(true);
		});
	}

	void create(bool channel) {
		auto ok = false;
		const auto title = QInputDialog::getText(this,
			channel ? u"New channel"_q : u"New group"_q,
			u"Name (up to 80 characters)"_q, QLineEdit::Normal, {}, &ok).trimmed();
		if (!ok) return;
		if (title.isEmpty() || title.toUcs4().size() > 80) {
			status(u"Choose a name between 1 and 80 characters."_q);
			return;
		}
		enter({
			{ u"action"_q, u"create"_q },
			{ u"kind"_q, channel ? u"channel"_q : u"group"_q },
			{ u"title"_q, title },
			{ u"nonce"_q, Nonce() },
		});
	}

	void join() {
		auto ok = false;
		const auto code = QInputDialog::getText(this, u"Join with code"_q,
			u"Paste your group or channel invitation code."_q,
			QLineEdit::Normal, {}, &ok).trimmed();
		if (!ok) return;
		enter({ { u"action"_q, u"join"_q }, { u"code"_q, code } });
	}

	void invite() {
		const auto id = _id;
		const auto title = _title->text();
		status({});
		Request(this, {
			{ u"action"_q, u"invite"_q },
			{ u"id"_q, id },
		}, [=, this](const Object &result) {
			if (failed(result) || !_spaces.contains(id) || !isVisible()) return;
			const auto code = result.value(u"code"_q).toString();
			auto box = QDialog(this);
			box.setWindowTitle(u"Invite to %1"_q.arg(title));
			const auto layout = new QVBoxLayout(&box);
			layout->addWidget(Label(u"Share privately. This code works once and expires in 24 hours."_q));
			const auto field = new QLineEdit(code, &box);
			field->setReadOnly(true);
			field->setMinimumWidth(470);
			layout->addWidget(field);
			const auto row = new QHBoxLayout();
			row->addStretch();
			const auto copy = Button(u"Copy code"_q, [=] {
				QGuiApplication::clipboard()->setText(code);
				field->selectAll();
			});
			connect(copy, &QPushButton::clicked, copy, [=] { copy->setText(u"Copied"_q); });
			copy->setObjectName(u"primary"_q);
			row->addWidget(copy);
			row->addWidget(Button(u"Done"_q, [&box] { box.accept(); }));
			layout->addLayout(row);
			box.exec();
		});
	}

	void change(const Object &command) {
		status({});
		Request(this, command, [=, this](const Object &result) {
			if (!failed(result)) refresh();
		});
	}

	void members(int id, bool owner) {
		Request(this, {
			{ u"action"_q, u"members"_q },
			{ u"id"_q, id },
		}, [=, this](const Object &result) {
			if (failed(result) || id != _id || !isVisible()) return;
			auto names = QStringList();
			for (const auto &item : result.value(u"members"_q).toArray()) {
				names.push_back(item.toString());
			}
			if (names.empty()) return;
			auto box = QInputDialog(this);
			box.setWindowTitle(u"Members"_q);
			box.setOption(QInputDialog::UseListViewForComboBoxItems);
			box.setComboBoxItems(names);
			box.setLabelText(u"Owner · @%1"_q.arg(names.front()));
			if (!owner || names.size() == 1) {
				box.setOkButtonText(u"Done"_q);
				box.exec();
				return;
			}
			box.setOkButtonText(u"Remove member…"_q);
			box.setCancelButtonText(u"Done"_q);
			if (!box.exec() || id != _id) return;
			const auto target = box.textValue();
			if (target == _user || target.isEmpty()) {
				status(u"The owner must stay in the conversation."_q);
				return;
			}
			if (QMessageBox::question(this, u"Remove member"_q,
					u"Remove @%1 from this conversation?"_q.arg(target),
					QMessageBox::Yes | QMessageBox::No, QMessageBox::No) == QMessageBox::Yes) {
				change({
					{ u"action"_q, u"remove"_q },
					{ u"id"_q, id },
					{ u"username"_q, target },
				});
			}
		});
	}

	void manage() {
		const auto id = _id;
		const auto space = _spaces.value(id);
		const auto owner = space.value(u"owner"_q).toString() == _user;
		const auto muted = space.value(u"muted"_q).toBool();
		auto menu = QMenu(this);
		const auto people = menu.addAction(u"Members"_q);
		const auto keys = menu.addAction(u"Encryption keys"_q);
		const auto mute = menu.addAction(muted ? u"Unmute notifications"_q : u"Mute notifications"_q);
		const auto leave = owner ? nullptr : menu.addAction(u"Leave…"_q);
		const auto chosen = menu.exec(_options->mapToGlobal(QPoint(0, _options->height())));
		if (!chosen || id != _id) return;
		if (chosen == keys) {
			fingerprints(id);
		} else if (chosen == people) {
			members(id, owner);
		} else if (chosen == mute) {
			change({
				{ u"action"_q, u"mute"_q },
				{ u"id"_q, id },
				{ u"muted"_q, !muted },
			});
		} else if (chosen == leave && QMessageBox::question(this, u"Leave conversation"_q,
				u"Leave this conversation? You will need another code to rejoin."_q,
				QMessageBox::Yes | QMessageBox::No, QMessageBox::No) == QMessageBox::Yes) {
			change({ { u"action"_q, u"leave"_q }, { u"id"_q, id } });
		}
	}

	struct Draft {
		QString text;
		QByteArray image;
		QString nonce;
	};
	const QString _user;
	QMap<int, Object> _spaces;
	QMap<int, Object> _posts;
	QMap<int, Draft> _drafts;
	QByteArray _image;
	QString _nonce;
	QTimer _fallback, _seenTimer, _hideBanner;
	int _id = 0, _wanted = 0, _epoch = 0, _noticeId = 0;
	bool _refreshing = false, _again = false, _force = false, _offline = false;
	bool _more = false, _loading = false, _reload = false, _jump = false;
	bool _reading = false, _sending = false;
	QString _query;
	int _latest = 0;
	bool _savedOnly = false, _switching = false;
	QWidget *_filters = nullptr;
	QLineEdit *_find = nullptr;
	QPushButton *_saved = nullptr;
	QListWidget *_list = nullptr;
	QScrollArea *_scroll = nullptr;
	QWidget *_composer = nullptr;
	QPlainTextEdit *_text = nullptr;
	QLabel *_title = nullptr, *_detail = nullptr, *_status = nullptr;
	QLabel *_photo = nullptr, *_readOnly = nullptr;
	QPushButton *_call = nullptr, *_invite = nullptr, *_options = nullptr, *_new = nullptr;
	QPushButton *_remove = nullptr, *_send = nullptr, *_banner = nullptr;
};

QPointer<SpacesWindow> Instance;

} // namespace

void SetupLocalSpaces(QWidget *parent) {
	if (!Instance && parent && !SocketPath().isEmpty()) {
		Instance = new SpacesWindow(parent);
	}
}

void ShowLocalFingerprints() {
	if (Instance) Instance->fingerprints(0);
}

void ShowLocalSpaces(SpaceAction action) {
	if (Instance) Instance->openAction(action);
}

} // namespace Core
