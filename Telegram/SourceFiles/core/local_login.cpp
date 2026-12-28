/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "core/local_login.h"

#include <QtCore/QFileInfo>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QRegularExpression>
#include <QtCore/QTimer>
#include <QtGui/QPainter>
#include <QtNetwork/QLocalSocket>
#include <QtWidgets/QApplication>
#include <QtWidgets/QDialog>
#include <QtWidgets/QLabel>
#include <QtWidgets/QLineEdit>
#include <QtWidgets/QPushButton>
#include <QtWidgets/QVBoxLayout>

namespace Core {
namespace {

QString SignedInUsername;

enum class Page {
	Login,
	Register,
	Waiting,
	Revoke,
};

[[nodiscard]] bool ValidUsername(const QString &text) {
	static const auto Pattern = QRegularExpression(u"\\A[a-z][a-z0-9_]{3,23}\\z"_q);
	return Pattern.match(text).hasMatch();
}

[[nodiscard]] QPixmap ChatIcon() {
	auto result = QPixmap(168, 168);
	result.setDevicePixelRatio(2.);
	result.fill(Qt::transparent);
	auto p = QPainter(&result);
	p.setRenderHint(QPainter::Antialiasing);
	p.setPen(Qt::NoPen);
	auto gradient = QLinearGradient(42., 0., 42., 84.);
	gradient.setColorAt(0., QColor(77, 186, 245));
	gradient.setColorAt(1., QColor(32, 144, 222));
	p.setBrush(gradient);
	p.drawEllipse(QRectF(0., 0., 84., 84.));
	p.setBrush(Qt::white);
	p.drawRoundedRect(QRectF(19., 23., 46., 33.), 14., 14.);
	p.drawPolygon(QPolygonF{ QPointF(28., 51.), QPointF(26., 63.), QPointF(43., 52.) });
	p.setBrush(QColor(47, 159, 230));
	for (const auto x : { 32, 42, 52 }) {
		p.drawEllipse(QPointF(x, 40.), 2.8, 2.8);
	}
	return result;
}

class LoginDialog final : public QDialog {
public:
	LoginDialog() {
		setWindowTitle(u"Desktop Chat"_q);
		setWindowIcon(QIcon(ChatIcon()));
		setFixedWidth(452);
		setStyleSheet(QString::fromLatin1(R"(
			QDialog { background: #ffffff; }
			QLabel, QLineEdit, QPushButton { font-size: 14px; color: #172534; }
			QLabel#heading { font-size: 24px; font-weight: 600; }
			QLabel#caption { color: #586e81; }
			QLabel#message { color: #bb3340; font-size: 13px; }
			QLabel#field { font-size: 13px; font-weight: 600; }
			QLineEdit { background: #ffffff; padding: 0 12px;
				border: 1px solid #cbd7df; border-radius: 9px;
				selection-background-color: #278ece; selection-color: #ffffff; }
			QLineEdit:focus { border: 2px solid #299ee9; padding: 0 11px; }
			QLineEdit:disabled { color: #6a7b88; background: #f4f7f9; }
			QPushButton { border: 0; background: transparent; color: #137bbb;
				font-weight: 600; border-radius: 8px; padding: 5px; }
			QPushButton:hover, QPushButton:focus { background: #eef7fe; }
			QPushButton#secondary { color: #526e83; font-size: 13px; font-weight: 400; }
			QPushButton#primary { color: white; background: #218fd6; font-size: 15px; }
			QPushButton#primary:hover { background: #1982c5; }
			QPushButton#primary:pressed { background: #1170ad; }
			QPushButton#primary:disabled { background: #8abfdf; }
			QPushButton#reveal { font-size: 12px; }
		)"));
		const auto layout = new QVBoxLayout(this);
		layout->setContentsMargins(44, 30, 44, 24);
		layout->setSpacing(0);
		const auto logo = new QLabel(this);
		logo->setPixmap(ChatIcon());
		layout->addWidget(logo, 0, Qt::AlignHCenter);
		layout->addSpacing(14);
		_heading = label(layout, u"heading"_q);
		layout->addSpacing(6);
		_caption = label(layout, u"caption"_q);
		layout->addSpacing(10);
		_user = field(layout, u"Username"_q, u"username"_q, u"Your username"_q);
		_invite = field(layout, u"Invitation code"_q, u"invite"_q, u"Paste your single-use code"_q);
		_secret = field(layout, u"Passphrase"_q, u"passphrase"_q, QString());
		_confirm = field(layout, u"Confirm passphrase"_q, u"confirm"_q, u"Repeat your passphrase"_q);
		for (const auto edit : { _invite, _secret, _confirm }) {
			edit->setEchoMode(QLineEdit::Password);
			edit->setInputMethodHints(Qt::ImhHiddenText
				| Qt::ImhSensitiveData | Qt::ImhNoPredictiveText);
		}
		_reveal = new QPushButton(u"Show"_q, _secret);
		_reveal->setObjectName(u"reveal"_q);
		_reveal->setAutoDefault(false);
		_reveal->setCheckable(true);
		_reveal->setCursor(Qt::PointingHandCursor);
		_reveal->setGeometry(294, 6, 62, 31);
		_secret->setTextMargins(0, 0, 64, 0);
		connect(_reveal, &QPushButton::toggled, this, [=](bool show) {
			_secret->setEchoMode(show ? QLineEdit::Normal : QLineEdit::Password);
			_reveal->setText(show ? u"Hide"_q : u"Show"_q);
		});
		_message = label(layout, u"message"_q);
		_message->setMinimumHeight(42);
		_primary = button(layout, u"primary"_q, 46);
		_primary->setDefault(true);
		layout->addSpacing(10);
		_switch = button(layout, u"switch"_q, 35);
		_revoke = button(layout, u"secondary"_q, 32);
		_revoke->setText(u"Sign out all devices"_q);
		connect(_switch, &QPushButton::clicked, this, [=] {
			showPage((_page == Page::Login) ? Page::Register : Page::Login);
		});
		connect(_revoke, &QPushButton::clicked, this, [=] { showPage(Page::Revoke); });
		connect(_primary, &QPushButton::clicked, this, [=] { submit(); });
		_poll.setSingleShot(true);
		_timeout.setSingleShot(true);
		connect(&_poll, &QTimer::timeout, this, [=] { send(u"poll"_q); });
		connect(&_timeout, &QTimer::timeout, this, [=] { finish({}); });
		showPage(Page::Login);
	}

private:
	QLabel *label(QVBoxLayout *layout, const QString &name) {
		const auto result = new QLabel(this);
		result->setObjectName(name);
		result->setAlignment(Qt::AlignCenter);
		result->setWordWrap(true);
		result->setTextFormat(Qt::PlainText);
		layout->addWidget(result);
		return result;
	}

	QLineEdit *field(
			QVBoxLayout *layout,
			const QString &title,
			const QString &id,
			const QString &hint) {
		const auto row = new QWidget(this);
		const auto stack = new QVBoxLayout(row);
		stack->setContentsMargins(0, 12, 0, 0);
		stack->setSpacing(5);
		const auto name = new QLabel(title, row);
		name->setObjectName(u"field"_q);
		const auto edit = new QLineEdit(row);
		edit->setObjectName(id);
		edit->setAccessibleName(title);
		edit->setPlaceholderText(hint);
		edit->setFixedHeight(43);
		edit->setMaxLength(512);
		name->setBuddy(edit);
		stack->addWidget(name);
		stack->addWidget(edit);
		layout->addWidget(row);
		return edit;
	}

	QPushButton *button(QVBoxLayout *layout, const QString &id, int height) {
		const auto result = new QPushButton(this);
		result->setObjectName(id);
		result->setFixedHeight(height);
		result->setCursor(Qt::PointingHandCursor);
		result->setAutoDefault(false);
		layout->addWidget(result);
		return result;
	}

	void clearSecrets() {
		_reveal->setChecked(false);
		_secret->clear();
		_confirm->clear();
		_invite->clear();
	}

	void showPage(Page page) {
		_page = page;
		_poll.stop();
		clearSecrets();
		_message->clear();
		const auto login = page == Page::Login;
		const auto signup = page == Page::Register;
		const auto waiting = page == Page::Waiting;
		setWindowTitle(waiting
			? u"Waiting for your contact · Desktop Chat"_q
			: u"Desktop Chat"_q);
		_user->parentWidget()->setVisible(!waiting);
		_secret->parentWidget()->setVisible(!waiting);
		_confirm->parentWidget()->setVisible(signup);
		_invite->parentWidget()->setVisible(signup);
		_switch->setVisible(!waiting);
		_revoke->setVisible(login);
		_switch->setText(login ? u"Create an account"_q : u"Back to sign in"_q);
		_secret->setPlaceholderText(signup
			? u"15 to 128 characters"_q
			: u"Enter your passphrase"_q);
		if (waiting) {
			_heading->setText(u"Waiting for your contact"_q);
			_caption->setText(u"Signed in as @%1. This window will open your chat when the second invitation is accepted."_q.arg(_user->text()));
			_action = u"Use a different account"_q;
			_poll.start(1800);
		} else if (signup) {
			_heading->setText(u"Create an account"_q);
			_caption->setText(u"Use your invitation to join a private chat."_q);
			_action = u"Create account"_q;
		} else if (login) {
			_heading->setText(u"Sign in to Desktop Chat"_q);
			_caption->setText(u"Enter your account details to continue."_q);
			_action = u"Sign in"_q;
		} else {
			_heading->setText(u"Sign out all devices"_q);
			_caption->setText(u"Confirm your account details to end all of your active sessions."_q);
			_action = u"Sign out all devices"_q;
		}
		_primary->setText(_action);
		(waiting ? static_cast<QWidget*>(_primary) : _user)->setFocus();
		layout()->activate();
		setFixedHeight(layout()->sizeHint().height());
	}

	void error(const QString &text, QLineEdit *field = nullptr) {
		_message->setStyleSheet(u"color: #b32636;"_q);
		_message->setText(text);
		if (field) {
			field->setFocus();
		}
	}

	void submit() {
		if (_socket) {
			return;
		} else if (_page == Page::Waiting) {
			_poll.stop();
			send(u"cancel"_q);
			return;
		}
		const auto user = _user->text().trimmed().toLower();
		if (!ValidUsername(user)) {
			error(u"Start with a letter. Use 4–24 letters, digits or underscores."_q, _user);
			return;
		}
		_user->setText(user);
		const auto signup = _page == Page::Register;
		if (signup && _invite->text().trimmed().isEmpty()) {
			error(u"Enter your invitation code."_q, _invite);
			return;
		}
		const auto length = _secret->text().toUcs4().size();
		if (length < 15 || length > 128) {
			error(u"Use a passphrase with 15 to 128 characters."_q, _secret);
			return;
		} else if (signup && _secret->text() != _confirm->text()) {
			error(u"The passphrases do not match."_q, _confirm);
			return;
		}
		send(signup
			? u"register"_q
			: (_page == Page::Login ? u"login"_q : u"logout_all"_q));
	}

	void setBusy(bool busy) {
		for (const auto field : { _user, _invite, _secret, _confirm }) {
			field->setEnabled(!busy);
		}
		for (const auto button : { _primary, _switch, _revoke }) {
			button->setEnabled(!busy);
		}
		_primary->setText((busy && _page != Page::Waiting)
			? u"Please wait…"_q
			: _action);
	}

	void send(const QString &operation) {
		_message->clear();
		_reveal->setChecked(false);
		setBusy(true);
		_socket = new QLocalSocket(this);
		_socket->setReadBufferSize(4096);
		connect(_socket, &QLocalSocket::connected, this, [=] {
			auto data = QJsonObject{ { u"op"_q, operation } };
			if (_page != Page::Waiting) {
				data.insert(u"username"_q, _user->text());
				data.insert(u"password"_q, _secret->text());
				if (_page == Page::Register) {
					data.insert(u"invite"_q, _invite->text().trimmed());
				}
				_secret->clear();
				_confirm->clear();
			}
			_socket->write(QJsonDocument(data).toJson(QJsonDocument::Compact) + '\n');
		});
		connect(_socket, &QLocalSocket::readyRead, this, [=] {
			if (_socket->canReadLine()) {
				finish(QJsonDocument::fromJson(_socket->readLine(4096)).object());
			}
		});
		connect(_socket, &QLocalSocket::errorOccurred, this, [=] { finish({}); });
		_timeout.start(45000);
		_socket->connectToServer(qEnvironmentVariable("TDESKTOP_LAB_LOGIN"));
	}

	void finish(const QJsonObject &data) {
		if (!_socket) {
			return;
		}
		_timeout.stop();
		_socket->disconnect(this);
		_socket->deleteLater();
		_socket = nullptr;
		setBusy(false);
		const auto status = data.value(u"status"_q).toString();
		const auto code = data.value(u"code"_q).toString();
		if (status == u"ready"_q) {
			const auto actor = data.value(u"actor"_q).toInt();
			const auto user = data.value(u"username"_q).toString();
			if ((actor != 101 && actor != 202)
				|| !ValidUsername(user)
				|| user != _user->text()
				|| !QFileInfo::exists(qEnvironmentVariable("TDESKTOP_LAB_SOCKET"))
				|| !qputenv("TDESKTOP_LAB_ACTOR", QByteArray::number(actor))) {
				error(u"Could not open this session. Please restart Desktop Chat."_q);
				return;
			}
			SignedInUsername = user;
			clearSecrets();
			accept();
		} else if (status == u"waiting"_q) {
			showPage(Page::Waiting);
		} else if (status == u"cancelled"_q || status == u"revoked"_q) {
			showPage(Page::Login);
			if (status == u"revoked"_q) {
				_message->setStyleSheet(u"color: #16724e;"_q);
				_message->setText(u"Signed out on all devices."_q);
			}
		} else if (code == u"keys"_q) {
			showPage(Page::Login);
			error(u"Cannot verify the encryption keys. Check the original device and key files."_q, _secret);
		} else if (code == u"expired"_q) {
			showPage(Page::Login);
			error(u"Your session ended. Sign in again."_q, _secret);
		} else if (_page == Page::Waiting) {
			error(u"Connection interrupted. Trying again…"_q);
			_poll.start(3000);
		} else if (code == u"denied"_q || code == u"invalid"_q) {
			error((_page == Page::Register)
				? u"Could not register. Check the invitation and choose an unused username."_q
				: u"Check your username and passphrase or try again later."_q, _secret);
		} else {
			error(u"Cannot reach the chat service. Check your connection and try again."_q, _secret);
		}
	}

	Page _page = Page::Login;
	QString _action;
	QLabel *_heading = nullptr;
	QLabel *_caption = nullptr;
	QLabel *_message = nullptr;
	QLineEdit *_user = nullptr;
	QLineEdit *_invite = nullptr;
	QLineEdit *_secret = nullptr;
	QLineEdit *_confirm = nullptr;
	QPushButton *_reveal = nullptr;
	QPushButton *_primary = nullptr;
	QPushButton *_switch = nullptr;
	QPushButton *_revoke = nullptr;
	QLocalSocket *_socket = nullptr;
	QTimer _timeout;
	QTimer _poll;

};

} // namespace

bool SignInToLocalChat() {
	const auto quit = QApplication::quitOnLastWindowClosed();
	QApplication::setQuitOnLastWindowClosed(false);
	const auto result = LoginDialog().exec();
	QApplication::setQuitOnLastWindowClosed(quit);
	return result == QDialog::Accepted;
}

QString LocalChatUsername() {
	return SignedInUsername;
}

} // namespace Core
