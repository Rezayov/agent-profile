# Agent Profiles

A terminal dashboard for switching between accounts in agent CLIs and macOS desktop apps. Install the agent CLIs separately and put them on `PATH`. Running from source requires Python 3.9+ with `curses` on macOS or Linux.

## macOS binary

On Apple Silicon, run `./bin/agent-profile` to use the bundled executable. It includes a Python runtime and uses the same profile database as `./agent-profile`. For Homebrew's standard Apple Silicon `PATH`, you can install it with:

```sh
install -m 755 ./bin/agent-profile /opt/homebrew/bin/agent-profile
```

## Open the dashboard

From this directory, run:

```sh
./agent-profile
```

1. Click a detected harness tab or press its number. **Tab** cycles through the available harnesses.
2. Press **A** to add a profile. Give it a label such as `Work` or `Personal`.
3. Press **L** on that profile and follow the agent's sign-in prompts. For Antigravity, complete Google sign-in inside `agy`. For OpenCode, connect each provider you want in that profile.
4. Press **Enter** to make the selected profile active for future launches, or **O** to open the selected profile once.

**↑/↓** moves through profiles, **/** searches labels, **R** renames, and **D** opens a removal confirmation. The **System** entry uses the agent's existing setup. Removing an active managed profile selects System again. Removal permanently deletes that profile's local login, configuration, and sessions without deleting the provider account.

## Detect installed harnesses and accounts

The dashboard scans `PATH` when it opens. Press **F** to rescan after installing a CLI or signing in from another terminal. Each supported CLI gets its own tab. A harness with saved managed profiles remains visible if its binary goes missing.

Click a profile or highlight it with **↑/↓**. The right pane automatically shows how that profile launches and the account details available locally. Those can include name, email, provider, organization, plan, sign-in method, and credential dates. Press **I** to expand the details when you need more space. In that view, **←/→** moves between accounts and **↑/↓** scrolls.

```sh
agent-profile discover
agent-profile discover opencode --json
agent-profile accounts codex System
agent-profile accounts opencode Work --json
```

## Desktop app profiles on macOS

The dashboard also checks installed application bundles in standard macOS locations, Homebrew Cask directories, and Spotlight. Each recognized app gets a tab. Use **Tab** or click a tab to reach apps beyond the first nine numeric shortcuts.

| App | Managed profiles |
| --- | --- |
| ChatGPT and Claude Desktop | One separate web session per profile in Chrome, Brave, Edge, or Chromium. **System** opens the installed native app. |
| ZCode and DeepSeek Harness | Launch the installed app with per-profile local data. Sign in through the app. For browser sign-in callbacks, close other instances of the same app before signing in. |
| VS Code | Separate editor data and extensions. Install your agent extension and sign in inside each profile. |
| Cursor, Windsurf, Antigravity App, OpenCode App | Launch the original desktop app and use its own account controls. |

Press **A** to create a desktop profile, **L** to open it and sign in, and **Enter** to switch and open it. **O** opens the highlighted profile once. For desktop accounts, view the current identity inside the app. Removing a managed profile deletes its local browser or editor data after the profile's process closes.

```sh
agent-profile add chatgpt Work
agent-profile login --profile Work chatgpt
agent-profile use chatgpt Work
agent-profile run chatgpt
```

Linked profiles reuse the current login from the original CLI setup. Open them with **O**. Renaming a linked profile changes its display label. Removing one deletes the link only. To keep another account signed in separately, create a managed profile with **A** and sign in with **L**.

## Separate OpenCode accounts

Create one managed profile per account. Each profile has its own home, native login, sessions, preferences, and local server. For an independent Claude session history, create a managed profile and sign in there.

Press **M** on a managed OpenCode profile to enter its default model in `provider/model` format. A blank value restores OpenCode's default selection. The setting applies to new sessions. OpenCode keeps the model already selected in a resumed session.

```sh
agent-profile model Work anthropic/claude-sonnet-5-5
agent-profile run --profile Work opencode
```

Press **O** to launch the selected profile from the dashboard. For a plain `opencode` command to use the active profile, load the shell functions described below.

## Manage profile history

Select a profile, then click **Manage History** in its details pane or press **H**. Select a session and press **Enter** or **Space**, or click **Enter Manage**. Choose **Private** or **Public** with **←/→** or the mouse, then press **Enter** or click **Save**.

Use **←/→** in the session list to switch profiles, **S** to toggle **History share** for the project, and **R** to rescan local history.

| History share | Default for new sessions |
| --- | --- |
| **Off** (initial setting) | `private+<profile-id>`, visible in the owning profile |
| **On** | `public`, visible in every agent profile in this project |

Each profile shows public sessions alongside its own private sessions. Changing the setting affects new sessions. Use the tag action to change an existing session. The project is the Git working tree when present, or the current directory otherwise.

History lists session metadata inside Agent Profiles. It reads supported agents’ local session stores without changing their native history menus. Sessions from a linked profile's shared native store are indexed under System. If OpenCode App uses the same server as the OpenCode CLI, that store is indexed once under OpenCode System. Cloud-only conversations and sessions from app versions without a supported local format can be registered by ID and optional conversation link. Opening a conversation link still uses the provider’s own account permissions.

```sh
./agent-profile history share on
./agent-profile history list codex --profile Work
./agent-profile history tag codex SESSION_ID private --profile Work
./agent-profile history add chatgpt SESSION_ID --profile Work --title "Project notes" --url "https://chatgpt.com/c/SESSION_ID"
```

## Launch from your shell

Run this once in your current zsh or Bash session to make `agy`, `codex`, and `opencode` follow the dashboard's active selections:

```sh
eval "$(./agent-profile shell-init)"
```

To enable the functions in new terminals, put the same line in `~/.zshrc` or `~/.bashrc` with the full path to `agent-profile` in place of `./agent-profile`. Use `command codex`, `command opencode`, or `command agy` to call the original binary directly. The dashboard and the explicit `run` command work without shell integration.

```sh
./agent-profile add codex 'Work Account'
./agent-profile login --profile 'Work Account' codex
./agent-profile use codex 'Work Account'
./agent-profile run codex --version
./agent-profile run --profile System codex --version
./agent-profile list
```

Use `./agent-profile --help` for the complete CLI. Put `--profile NAME` before the agent name for a one-off launch. Arguments after the agent name go to the agent. `./agent-profile remove codex 'Work Account' --yes` is the non-interactive removal form.

## How profiles are stored

Profiles live under `~/.local/share/agent-profile` by default, or under `$XDG_DATA_HOME/agent-profile` when set. `AGENT_PROFILE_HOME` can point to a dedicated private directory. The working directory stays the same when launching any agent.

| Agent | Managed profile |
| --- | --- |
| Antigravity | Runs `agy` with an isolated home so it can keep a separate Google OAuth session in its own local storage. This uses `agy`'s file fallback. On Linux, switching depends on the installed build supporting that fallback when the desktop keyring is unavailable. Shell tools inside `agy` also see the profile home, so personal dotfiles and Keychain-based tools may be unavailable there. |
| Codex | Uses a dedicated `CODEX_HOME` and Codex's file credential store. Sign in through Codex. The credentials in the profile's `auth.json` are sensitive. |
| OpenCode | Uses a private home, XDG directories, and a local server for each managed profile. Provider credentials exported by the parent shell are excluded. OpenCode still reads the current project's configuration and instructions. |

Use a separate sign-in for each managed profile. The manager stores profile labels and selections in SQLite. The agent CLIs manage their own credentials inside the private profile directories.

## License

Agent Profiles is licensed under the [MIT License](LICENSE).

## References

- [Antigravity authentication](https://antigravity.google/docs/install?tab=cli) and [Antigravity home isolation](https://github.com/tranquocthong/agy-switcher#how-it-works)
- [Codex authentication](https://learn.chatgpt.com/docs/auth?surface=cli)
- [OpenCode provider accounts](https://opencode.ai/docs/cli/providers) and [OpenCode background service](https://opencode.ai/docs/cli/#background-service)
