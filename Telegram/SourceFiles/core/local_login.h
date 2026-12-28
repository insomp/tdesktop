/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#include <QtCore/QString>

namespace Core {

[[nodiscard]] bool SignInToLocalChat();
[[nodiscard]] QString LocalChatUsername();

} // namespace Core
