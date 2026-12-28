/*
This file is part of Telegram Desktop,
the official desktop application for the Telegram messaging service.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "core/launcher.h"

#if defined(TDESKTOP_LOCAL_LAB) && defined(__linux__)
#include <array>
#include <cerrno>
#include <cstddef>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>

namespace {

[[nodiscard]] bool BlockInternetSockets() {
	auto rules = std::array<sock_filter, 7>{{
		BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(seccomp_data, nr)),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_socket, 0, 3),
		BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(seccomp_data, args[0])),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AF_INET, 2, 0),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AF_INET6, 1, 0),
		BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
		BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
	}};
	auto program = sock_fprog{
		.len = static_cast<unsigned short>(rules.size()),
		.filter = rules.data(),
	};
	return !prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
		&& !prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program);
}

} // namespace
#endif

extern "C" {
#include <openssl/crypto.h>
} // extern "C"

int main(int argc, char *argv[]) {
#if defined(TDESKTOP_LOCAL_LAB) && defined(__linux__)
	if (!BlockInternetSockets()) {
		return 2;
	}
#endif
	// OpenSSL's own atexit handler runs OPENSSL_cleanup() on the main thread
	// and frees the library globals while detached background tasks can still
	// be inside OpenSSL, so an ordinary quit can fault on a worker thread.
	// Suppressing that registration leaves the library state alive until the
	// process exits, which is the trade we want: the OS reclaims it anyway.
	OPENSSL_init_crypto(OPENSSL_INIT_NO_ATEXIT, nullptr);

	const auto launcher = Core::Launcher::Create(argc, argv);
	return launcher ? launcher->exec() : 1;
}
