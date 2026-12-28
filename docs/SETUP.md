# Setting it up

1. **Claude key.** Create an API key at <https://platform.claude.com/settings/keys>. The account needs credit. It is separate from a claude.ai subscription. Paste the key only into Render, never into chat or GitHub.
2. **Render.** In the dashboard choose New, Blueprint, and this repository. Render shows the price before you confirm ($13 a month). It asks for `ANTHROPIC_API_KEY`.
3. **Sign in.** On the `nightshift` web service open Environment and copy `SETUP_TOKEN`. Open the site, enter it, and choose a username and password.
4. **GitHub.** In Settings press Connect GitHub, confirm on GitHub, and choose the repositories it may use.
5. **First task.** Add a project, then a small task such as "Add a line about running the tests to the README".

## Connecting a project's hosts and database

- Add the keys below in Render, then the project's Render service ID (`srv-...`) or Vercel project ID (`prj_...`) under Change project details.
- Under Database, paste the connection string. A database user that can only read is the safest choice.
- If you connected GitHub before 2026-12-28, open the App on GitHub and accept its new permission to read issues.

## Optional settings

| Name | What it adds |
| --- | --- |
| `RENDER_API_KEY` | follows Render deploys, and can deploy, roll back and change settings |
| `VERCEL_TOKEN`, `VERCEL_TEAM_ID` | the same for Vercel |
| `NOTIFY_WEBHOOK_URL` | messages to Discord or Slack |
| `BREVO_API_KEY`, `EMAIL_FROM`, `NOTIFY_EMAIL_TO` | messages by email |
| `AGENT_MODEL`, `AGENT_EFFORT` | another Claude model or effort level |

Set the hosting and notification values on both services. The default model needs Anthropic's standard 30-day data retention.

## Trying it free

One free web service can run everything with a free database. Create the Blueprint with the path `render.free.yaml`. It is a trial, not the real thing: Render puts the service to sleep after 15 minutes without visitors, and deletes a free database about 30 days after it was made. A running agent keeps working during the sleep, but nothing is pushed until someone opens the page.
