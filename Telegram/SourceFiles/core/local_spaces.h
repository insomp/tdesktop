/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

class QWidget;

namespace Core {

enum class SpaceAction {
	Open,
	Group,
	Channel,
	Join,
};

void SetupLocalSpaces(QWidget *parent);
void ShowLocalSpaces(SpaceAction action = SpaceAction::Open);
void ShowLocalFingerprints();

} // namespace Core
