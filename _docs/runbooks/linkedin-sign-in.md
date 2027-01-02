# LinkedIn sign-in

DataTalks.Club uses the **DataTalks.Club Slack** developer app. The app needs
the **Sign In with LinkedIn using OpenID Connect** product on the Standard
tier. In the app's **Auth** tab, register these exact authorized redirect URLs,
including the trailing slash.

- Staging: `https://dev.datatalks.club/accounts/linkedin/login/callback/`
- Production: `https://datatalks.club/accounts/linkedin/login/callback/`

Once LinkedIn grants access and the staging redirect is registered, configure
the staging site's LinkedIn SocialApp through
`PUT /api/v1/admin/auth/providers/linkedin` on `dev.datatalks.club`. Obtain
`client_id` and `client_secret` from the DataOps secret
`website-production.linkedin-app` in the same process that sends the
authenticated request. Keep values out of command arguments, captured output,
and files. The API request fields are `client_id` and `secret`.

For the profile experiment, add `"capture_oidc_profile_shape": true` to the
staging LinkedIn SocialApp's `settings` using a staging-only operator session.
Use a regular LinkedIn member with a verified primary email and a visible
LinkedIn identity or workplace verification badge to test the profile signal.
The member should open [staging sign-in](https://dev.datatalks.club/accounts/login/) and choose
**Continue with LinkedIn**. The app builds the authorization URL with
`openid profile email` and creates OAuth state inside the member's browser
session. Complete the LinkedIn authorization in that same browser.

An authorized operator can read
`SocialAccount.extra_data["oidc_profile_shape"]` using the DTC test user ID
and provider `linkedin`. Its `id_token` and `userinfo` maps preserve every
field name and JSON shape, actual boolean values, and recognized status values.
The snapshot omits tokens and personal claim values. Report separately what
each source returned, including verification-related fields. Remove the
temporary capture flag and snapshot once the experiment is complete. For
production enablement, configure the separate production SocialApp only after
the staging flow has passed.

The LinkedIn OIDC `email_verified` field confirms control of an email address.
LinkedIn member identity and workplace categories require the separate
Verified on LinkedIn product, which this app lacks. LinkedIn has closed
[Development tier](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/verified-on-linkedin/guides/quickstart)
and [Lite tier](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/verified-on-linkedin/guides/upgrade-to-lite-tier)
access to new applicants.
