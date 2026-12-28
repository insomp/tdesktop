# Desktop groups and channels

This is a Phase 4 preview for the invitation-only [account service](ACCOUNTS.md).
Use a dedicated local-lab Desktop build, matching launcher and matching service.
The old offline fixture has no account identity and cannot access this feature.

## Open a conversation

1. Register or sign in with a test account. Both people in the account pair
   must finish registration. Keep the usual pinned conversation for direct text.
2. Open **Groups and channels** from Desktop's main menu or press **Ctrl+Shift+G**
   in the main window. The group and channel list opens in its own window.
3. Choose **+ New** and select a group or a channel. Choose **Invite** and
   **Copy code**, then share that code privately. It works once for 24 hours.
   Issue a different code for each person.
4. In the other account, choose **Join with code** and paste that code.
   The codes that create accounts are separate and cannot join a conversation.
   Members can decrypt messages and photos sent to them after joining.

In groups every member can send. In channels the owner publishes and
subscribers read. To include a third person, register a second pair on the
same service and invite that person. Membership grants no access to anyone
else's direct conversation.

## Messages and alerts

Choose **Call** for voice or video in private groups with two to six members. Choose **Manage** and **Encryption keys** to compare fingerprints. The [encrypted Desktop guide](ENCRYPTED.md) describes these features and local search.

Press **Enter** to send and **Shift+Enter** for a line break. Choose **Photo**
to preview a JPEG or PNG, then attach it with or without text. Readers use
**View photo** and can save a copy. The shared copy is a resized JPEG.
A PNG's transparent areas become white. Use **Earlier messages** to page
back in batches of 32.

The list displays unread counts. Opening a conversation in the focused window
and reaching the bottom marks its loaded messages read. New activity can show
a brief banner in the main window while signed in. Click it to open the
conversation. **Manage** lets each member mute or unmute alerts without
clearing the unread count. There are no background push notifications after
Desktop closes.

Open **Manage** and choose **Members** to view usernames. The owner can
remove other people. Other members can leave. Leaving or removal ends access
through the service, including photo retrieval. It does not erase previous
messages, downloaded files or other copies. Rejoining requires an unused code.

## Data and limits

- The service checks the signed-in account's membership for every conversation
  operation. Room codes are stored as digests. Group messages, photos, read
  position and mute settings reside in the service's account database.
  Direct messages remain in the individual pair databases.
- A conversation allows 256 members and 64 MiB of encrypted
  message and photo data including envelope overhead. Each account can belong to 100 conversations.
  Names allow 80 printable characters. Each post allows 4,096 characters and
  one JPEG up to 512 KiB and 2,048 pixels per side. Input photos are limited
  to 32 MiB, 32 megapixels and 16,384 pixels per side.
- This preview supports photos in groups and channels. Direct chats remain
  text-only for messaging. Arbitrary files, ownership transfers and deletion
  are outside this preview.
- Use invented accounts, messages and images. The server can see
  membership, titles, timestamps, read state and other metadata.
  Keep this service private. Do not publish its state or private launchers.
