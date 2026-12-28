/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "base/assertion.h"

#include <cstdio>

namespace base::assertion {

void log(const char *message, const char *file, int line) {
	std::fprintf(stderr, "Assertion failed in %s at %d. %s\n", file, line, message);
}

} // namespace base::assertion
