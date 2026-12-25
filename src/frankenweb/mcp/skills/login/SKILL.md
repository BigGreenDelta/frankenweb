---
name: login
description: Guide someone at their desktop through signing in to a supported site or refreshing its saved login.
argument-hint: "[site]"
---

# Guided site login

Use the installed `site-login` helper on the user's desktop. Ask one
question at a time with the client's clickable question tool (such as
`AskUserQuestion`) and wait for each answer. Include Cancel at every step.
Cancel, dismissal or a missing answer ends the flow without launching login.
If you cannot run commands on the user's interactive desktop or cannot ask
clickable questions, explain which capability is missing and stop.

0. Run `site-login capture --help` and read the supported site names from
   `--site`. If the helper is missing or a supplied site is absent from
   that list (case-insensitively), explain that the installed helper may
   be out of date or missing. Ask "Update the login helper?" with "Update"
   and "Cancel". Only after "Update", run
   `uv tool install --force 'frankenweb @ git+https://github.com/BigGreenDelta/frankenweb'`
   on the desktop. If the update succeeds, run `site-login capture --help`
   again and use the new list. If the update or help command fails, explain
   the blocker and stop.
1. Use a supplied site argument if it matches a supported name
   case-insensitively. Otherwise explain any unknown argument and ask
   "Which site do you want to sign in to?" with the supported names.
2. Run `site-login vaults` and ask "Which vault should hold the login?"
   using the returned names. Offer "New vault" and ask for its name in a
   separate question if chosen. If the name already exists, ask the user
   to choose the existing vault or enter a different name.
3. For an existing vault, run `site-login items --vault VAULT` and ask
   "Which item should hold the login?" Offer the returned titles and
   "New item". Offer only "New item" for a new vault. Ask for a new title
   separately and check it against the listed titles. If it already exists,
   ask the user to choose the existing item or enter a different title.
   Where the client limits choices, let the user page through the names.
   If a title is ambiguous, ask for a different destination.
4. Ask "How do you want to save the login?" Show the site, vault and item
   in the question. State whether the helper will create the vault or item
   or update the login field of an existing item. Offer these choices in order:
   - "Import from Firefox" - You're already signed in to SITE in Firefox.
     Quit Firefox first so recent cookies are on disk. The helper imports
     cookies for the site's login session and never copies bot-check cookies.
   - "Start login" - Open a sign-in window and sign in yourself.
   - "Cancel".

   Firefox import requires an existing vault. If a new vault was chosen,
   mark "Import from Firefox" unavailable and explain that only "Start login"
   can create the vault. If the client allows selection of an unavailable
   option, return to the choice without running the helper.

5. Run the selected command on the same desktop, passing each chosen name
   as one literal argument:

   - For "Import from Firefox", ask "Is Firefox closed?" with "Yes, closed"
     and "Cancel". After "Yes, closed", run
     `site-login import-firefox --site SITE --vault VAULT --item ITEM`.
     Report success only if the helper exits with status zero. Summarize its
     `Importable cookies` line using only cookie names and counts.
   - For "Start login", run `site-login capture --site SITE --vault VAULT --item ITEM`.
     Add `--new-vault` only for a confirmed new vault. Tell the user to finish
     signing in themselves in the window the helper opens. Leave all browser
     interaction to them. Report whether the helper succeeded using its exit
     status.

6. After either command saves successfully, call the web MCP `site_sessions`
   tool with `{"refresh": true, "site": "SITE"}`. Replace `SITE` with the
   site name used for the save. Read `refresh.status` first.

   - `rate_limited`: Wait `retry_after_s` seconds (up to 60), then call once
     more with the same arguments. If still rate limited, say "The login was
     saved. The router is still on cooldown, so status could not be verified."
   - `disabled`: "The login was saved. Automatic session discovery is disabled.
     Check the router host's SITE_SESSIONS setting."
   - `locked`: "The login was saved. The router's 1Password access is locked,
     so it could not verify the session."
   - `unavailable`: "The login was saved. The router could not check 1Password
     for the session."

   When `refresh.status` is `refreshed`, match SITE in `sessions` and use its
   `status`:

   - `loaded`: "The router loaded the saved session and found live login cookies."
   - `saved`: "The router found the saved session. Its login cookies have not
     been verified in memory."
   - `failed`: "The login was saved. The router could not read the saved item."
   - `expired`: "Login expired: run /web:login SITE." Replace SITE with the site name.
   - `not saved`: "The login was saved, but the router did not find a session
     for this site under the default item title in web-sessions."
   - `unknown` or a missing entry: "The login was saved. The router could
     not verify this site's session."

   If the tool call fails or is unavailable, say the login was saved and
   router status could not be verified.

Refreshing a login uses the same flow, with the existing item selected.

If the capture window gets stuck, offer the Firefox import flow above.
Have the user sign in to the site in Firefox and confirm the destination
item and an existing vault before asking whether Firefox is closed.

For `/web:login ebay`, choose the vault used for the AliExpress session
and select or create `eBay session`. Import from Firefox is quicker if
you're already signed in to both storefronts in Firefox.
For "Start login", the helper opens My eBay UK, which redirects to the UK
sign-in page when signed out. Once it detects the UK sign-in, it opens
My eBay US in the same window. Tell the user to sign in on both storefronts
when prompted. The helper saves automatically after it detects both sign-ins.

For `/web:login makerworld`, choose `web-sessions` and select or create
`MakerWorld session`. Import from Firefox is quicker if you're already
signed in to MakerWorld in Firefox.
For "Start login", the helper opens MakerWorld. Tell the user to click
Sign in, complete sign-in in the browser window, and return to MakerWorld.
The helper saves automatically once it detects the MakerWorld login cookie.

For `/web:login amazon`, choose `web-sessions` and select or create
`Amazon session`. Import from Firefox is quicker if you're already
signed in to Amazon UK in Firefox.
For "Start login", the helper opens Amazon UK sign-in in a browser window.
The user signs in there and completes any Amazon check or one-time code
themselves. The helper saves automatically after both Amazon UK login
cookies arrive.

For `/web:login reddit`, choose `web-sessions` and select or create
`Reddit session`. Import from Firefox is quicker if you're already
signed in to Reddit in Firefox. The router uses the session for
`reddit_posts` listings and search, which Reddit serves only to
signed-in visitors.
For "Start login", the helper opens the Reddit sign-in page. The user
signs in there and completes any check or one-time code themselves. The
helper saves automatically once the `reddit_session` login cookie arrives.

Use only the helper's help and name listings for discovery. Keep passwords,
codes, cookies, browser state and raw helper output out of the conversation
and any recordings. Leave router configuration alone. If discovery fails
or the desktop or vault client is unavailable, explain the blocker and
stop. If the helper fails or the window closes before completion, report
the failure and get a fresh confirmation before any retry.
