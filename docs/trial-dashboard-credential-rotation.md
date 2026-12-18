# Trial dashboard credential rotation

The operator should schedule this with the administrator. Do not send either
password or the session signing secret through chat, tickets, screenshots, command
arguments or diagnostic output. Rotate the dashboard password and its session
signing secret together so existing cookies are invalidated. Do not change the
runtime credentials or the scoped dashboard owner/Chief tokens for this rotation.

1. On `thor128`, use a trusted private terminal and a password manager to generate
   and store a unique replacement password and independent random session secret.
2. Use `sudoedit /etc/dab-trial/dashboard.env` in that private terminal. Replace
   only `DASHBOARD_PASSWORD` and `DASHBOARD_SESSION_SECRET`, preserving systemd
   environment-file quoting. Do not print or diff the file. Check its ownership
   and mode with `sudo stat -c '%a %U:%G' /etc/dab-trial/dashboard.env`.
3. At the agreed cutover, run `sudo systemctl restart dab-trial-dashboard.service`
   and check `systemctl is-active dab-trial-dashboard.service`. No runtime or
   inference service restart is required.
4. Confirm privately that an existing session no longer works, the old password
   is rejected, and the new password opens the expected project. Use an approved
   private connection or SSH tunnel; the trial service itself serves HTTP.
   If login fails, correct the new configuration locally rather than restoring
   the exposed password.

For automated live checks, use the browser context's request API to POST directly
to `/api/login`, reuse the context's cookie, and open the page only afterwards.
Do not put real credentials in DOM inputs that can appear in failed Playwright
assertions. Disable request tracing, HAR recording and debug logging during
authentication; return only a generic failure or status code. Redact any retained
diagnostics in systems you control. Historical tool output may be immutable;
treat a password exposed there as compromised until rotation is confirmed.
