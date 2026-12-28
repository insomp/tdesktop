/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/

#pragma once

#include <QtCore/QString>

class QWidget;

namespace Core {

void SetupLocalVoice(QWidget *parent);
void ShowLocalVoice();
void ShowLocalGroupCall(int space, const QString &title);

} // namespace Core
