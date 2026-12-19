-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Personal preferences saved on the account, so they follow the user to other browsers.
-- NULL = not chosen: the browser's language and the default theme apply.
ALTER TABLE users
    ADD COLUMN language TEXT,
    ADD COLUMN theme    TEXT;
