# This file is part of Telegram Desktop.
# For license and copyright information see https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL

add_executable(test_independent_backend)
init_non_host_target(test_independent_backend "(tests)")

target_precompile_headers(test_independent_backend PRIVATE ${src_loc}/mtproto/mtproto_pch.h)
nice_target_sources(test_independent_backend ${src_loc}
PRIVATE
    mtproto/details/mtproto_dump_to_text.cpp
    mtproto/details/mtproto_dump_to_text.h
    mtproto/independent_backend.h
    mtproto/mtproto_pch.h
    tests/test_independent_backend.cpp
)

target_include_directories(test_independent_backend PRIVATE ${src_loc})
target_link_libraries(test_independent_backend
PRIVATE
    tdesktop::td_scheme
    desktop-app::lib_tl
    desktop-app::lib_base
    desktop-app::external_zlib
)

set_target_properties(test_independent_backend PROPERTIES
    EXCLUDE_FROM_ALL TRUE
    EXCLUDE_FROM_DEFAULT_BUILD TRUE
    RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/test_independent_backend
)
