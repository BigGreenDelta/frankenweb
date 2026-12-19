---
name: login
description: Guide someone at their desktop through signing in to a supported site or refreshing its saved login.
argument-hint: "[site]"
---

# Guided site login

Use the installed `site-login` helper on the user's desktop, or run it as
`uv run site-login` from a Frankenweb checkout on that desktop. Ask one
question at a time with the client's clickable question tool (such as
`AskUserQuestion`) and wait for each answer. Include Cancel at every step.
Cancel, dismissal or a missing answer ends the flow without launching login.
If you cannot run commands on the user's interactive desktop or cannot ask
clickable questions, explain which capability is missing and stop.

1. Run `site-login capture --help` and take the supported site names from
   `--site`. Use a supplied site argument if it matches a supported name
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
4. Ask "Open the sign-in browser?" with "Start login" and "Cancel".
   Show the site, vault and item in the confirmation. State if the helper
   will create the vault or item or update the login field of an existing
   item. Wait for the explicit "Start login" answer for that destination.

After confirmation, run `site-login capture --site SITE --vault VAULT --item ITEM`
on the same desktop. Add `--new-vault` only for a confirmed new vault.
Pass each chosen name as one literal argument. Tell the user to finish
signing in themselves in the window the helper opens. Leave all browser
interaction to them. Report whether the helper succeeded using its exit
status. Refreshing a login uses the same flow, with the existing item
selected.

If the capture window gets stuck, have the user sign in in their regular Firefox, quit Firefox to flush recent cookies, and confirm the destination, then run `site-login import-firefox --site SITE --vault VAULT --item ITEM` on that desktop.

For `/web:login ebay`, choose the vault used for the AliExpress session
and select or create `eBay session`. Run
`site-login capture --site ebay --vault VAULT --item "eBay session"`.
The helper opens My eBay UK, which redirects to the UK sign-in page when
signed out. Once it detects the UK sign-in, it opens My eBay US in the
same window. Tell the user to sign in on both storefronts when prompted.
The helper saves automatically after it detects both sign-ins.

For `/web:login makerworld`, choose `web-sessions` and select or create
`MakerWorld session`. Run
`site-login capture --site makerworld --vault web-sessions --item "MakerWorld session"`.
The helper opens MakerWorld. Tell the user to click Sign in, complete
sign-in in the browser window, and return to MakerWorld. The helper saves
automatically once it detects the MakerWorld login cookie.

For `/web:login amazon`, choose `web-sessions` and select or create
`Amazon session`. Run
`site-login capture --site amazon --vault web-sessions --item "Amazon session"`.
The helper opens Amazon UK sign-in in a browser window. The user signs in
there and completes any Amazon check or one-time code themselves. The
helper saves automatically after both Amazon UK login cookies arrive.
If the window gets stuck, use the Firefox flow above with
`site-login import-firefox --site amazon --vault web-sessions --item "Amazon session"`.

Use only the helper's help and name listings for discovery. Keep passwords,
codes, cookies, browser state and raw helper output out of the conversation
and any recordings. Leave router configuration alone. If discovery fails
or the desktop or vault client is unavailable, explain the blocker and
stop. If the helper fails or the window closes before completion, report
the failure and get a fresh confirmation before any retry.
