# Short pages for the script-app judge

Hand-written pages, modelled on what each framework or site type sends. They are not recordings: no cookies, hosts or personal data. The ids match the PR 17 review.

| File | Page | Shell? |
|---|---|---|
| j1 | static, 120 chars of text and the Google tag | no |
| j2 | static, "Coming soon." and the Google tag | yes (body shows next to nothing) |
| j3 | static, 120 chars of text and 1340 chars of inline theme script | yes (inline code; a known false positive, kept from paid by the chain) |
| j4 | content only in `noscript`, empty `#root`, a bundle | yes |
| j5 | Next.js SSR, `#__next` holds content, `__NEXT_DATA__` as JSON | no |
| j6 | Nuxt 3 SSR, `#__nuxt` holds content between `<!--[-->` and `<!--]-->` | no |
| j7 | React 18 SSR, `#root` holds content between `<!--$-->` and `<!--/$-->` | no |
| j8 | Nuxt 2 SSR, content shown, 2 KB of `window.__NUXT__` inline | yes (inline code; a known false positive, kept from paid by the chain) |
| j9 | a redirect stub with `location.replace` | yes |
| j10 | a cookie consent stub with 3 KB of inline code | yes |
| j11 | Gatsby SSR, `#___gatsby` holds content | no |
| j12 | Vue 2 SSR, `#app` with `data-server-rendered` | no |
| j13 | 60 chars of text and a 1.2 KB `text/html` template script | no (a browser does not run it) |
| n1 | empty `#root` between 300 chars of nav and footer | yes |
| n2 | empty `#q-app` (Quasar), 120 chars of chrome | yes |
| n3 | empty `#react-root`, 120 chars of chrome | yes |
| n4 | empty `<my-app>` (Angular selector), 120 chars of chrome | yes |
| n5 | `#root` holding only a spinner, 120 chars of chrome | yes |
| n6 | a meta refresh stub, no script | no |
| n7 | empty `#root` with comments on separate lines, 60 chars beside it | yes |
| n8 | empty `#ROOT`, 60 chars beside it | yes |
