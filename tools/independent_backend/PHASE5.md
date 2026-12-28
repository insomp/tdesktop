# Historical Phase 5 Desktop preview

This page describes the earlier build only. For current calls, encryption,
privacy limits and key storage, use [the encrypted Desktop guide](ENCRYPTED.md).

Use the matching invitation-only [account service](ACCOUNTS.md), launcher
and local-lab build. The Windows shortcuts open the Linux build through WSLg.
The standard Telegram build is separate.

## Call your paired contact

1. Sign in on two desktops with both accounts from the same invitation pair.
   Each person must keep Desktop running. Use headsets to avoid echo.
2. Open **Calls** from the main menu or press **Ctrl+Shift+K** in the main
   window. Confirm the username in the call window. Select **Start voice call**.
3. The recipient can **Answer** or **Decline**. A call that has not been
   answered after 30 seconds ends. When several devices ring for the same
   account, the first answer connects. Declining ends the call for all devices.
4. The elapsed time appears once connected. **Mute** closes the microphone
   and leaves incoming audio on. **Unmute** reopens the default microphone.
   **End call**, Escape and closing the voice window end the call.
   Minimize the call window to keep talking while using chat.

The call uses the default OpenAL microphone and speakers. The microphone
opens only after the two endpoints connect. No outgoing audio is queued
for offline delivery. If audio initialization fails, check microphone access,
default audio devices and WSLg audio support before calling again.

The client encodes 20 ms mono Opus packets from 16 kHz audio. An independent
authenticated TLS stream carries signaling and voice through the private
service. The relay accepts up to ten dial attempts per account per minute.
It checks pair membership and session validity, bounds pending frames and
drops old audio. There is no recording or call history in the application.
The operator can access the audio in transit. Calls have no end-to-end
encryption or application-level echo cancellation. Video, conferences,
group calling, voicemail and calls to arbitrary accounts are outside this build.

## Search and save posts

Open **Groups and channels** and choose a conversation. Press **Ctrl+F**,
enter text and press **Enter** or choose **Find**. Search matches literal
text in the message or photo caption, ignoring case. It covers earlier
history in the selected conversation. Use **Earlier messages** for older
results. Use **Refresh** to update a filtered view.

Select the star on a post to save or remove a bookmark. Choose **Saved**
to list your bookmarks, optionally with search text. **All** restores the
normal conversation and your unsent draft. Filtered results do not advance
the read position. Only the signed-in member sees their own bookmarks through
the service. Leaving a conversation or being removed deletes that membership's
bookmarks. The original posts remain in the conversation.

## Operating limits

The [service guide](OPERATIONS.md) covers supervised startup, readiness,
offline snapshots and recovery. These are single-host deployment tools for
an invitation-only pilot on loopback. Use invented accounts and content.
The service stores readable messages, photos, bookmarks and password
verifiers. The [test plan](TESTING.md) includes the deferred acceptance cases.
This preview has no production sign-off.
