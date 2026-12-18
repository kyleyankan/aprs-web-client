# Your plugins

Put your own plugins here, one Python file (or folder) each, then name them in `PLUGINS=` in
`.env` and restart the app. See [docs/plugins.md](../docs/plugins.md).

A plugin imports from `app.plugins` only and reaches the app through `self.ctx`. Anything else
(`app.models`, `app.services`, `app.api`, `sqlalchemy`, `self.ctx.station`) is the app's inside
and can change in any release.

Everything in this folder except this file is ignored by git.
