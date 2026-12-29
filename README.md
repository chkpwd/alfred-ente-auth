# Ente Auth - Alfred Workflow for Ente Exports

Easily integrate your **Ente Auth** with Alfred using this simple workflow to query your Ente Auth TOTP accounts.

The workflow uses Ente CLI to export your secrets from Ente Auth and then stashes them securely into the macOS Keychain.

## 📸 Shots

![image1](./metadata/image.png)

## 🚀 Setup

> [Ente CLI](https://ente.com/help/cli/) (v0.4+) is required.

### 1. Install Ente CLI

#### Homebrew (Recommended)

You can install Ente CLI using [Homebrew](https://formulae.brew.sh/formula/ente-cli#default):

```bash
brew install ente-cli
```

Once installed, verify the installation:

```bash
ente --version
```

#### GitHub Release (Optional)

1. Visit the [Ente CLI releases page](https://github.com/ente/ente/releases?q=tag%3Aente-cli-v0).
2. Download the latest macOS archive (`-macos-arm64.tar.gz` for Apple Silicon or `-macos-amd64.tar.gz` for Intel).
3. Extract the `ente` binary, move it into a directory on your `PATH` (such as `/usr/local/bin` or `~/.local/opt/ente-cli/bin`), and make it executable:

   ```bash
   tar -xzf ente-cli-vX.Y.Z-macos-arm64.tar.gz
   sudo mv ente /usr/local/bin/ente
   sudo chmod +x /usr/local/bin/ente
   ```

Once installed, verify that it's working by running:

```bash
ente --version
```

### 2. Configure Ente CLI

- Run `ente account login --app auth` to log in to Ente Auth.
- Follow the prompts for your Ente email, password, and any required verification code (email OTP or 2FA).
- No export directory is needed. When you run `ente import` in Alfred, the workflow streams `ente auth export --no-input --plaintext --output -` directly into the macOS Keychain without writing plaintext secrets to disk.
- If you manage multiple Ente accounts, you can name an account during login with `ente account login --app auth --account <NAME>`, view saved accounts with `ente account list`, and select a default with `ente account switch <NAME>`.

> [!NOTE]
> Upgrading from an earlier Ente CLI (< v0.4)? Ente CLI v0.4+ does not import legacy saved logins or `config.yaml`. Log in again with `ente account login --app auth` (see `ente help migration`).

### 3. Install the Workflow

Download and open the workflow file from the [latest release](https://github.com/chkpwd/alfred-ente-auth/releases/latest) page.

Optional workflow configuration in Alfred:

- **Ente CLI Binary Path** (`ENTE_AUTH_BINARY_PATH`): Leave blank to auto-detect `ente` from `PATH`, `/opt/homebrew/bin/ente`, `/usr/local/bin/ente`, or `~/.local/opt/ente-cli/bin/ente`.
- **Ente Account Name** (`ENTE_ACCOUNT`): Leave blank to use the selected account from `ente account list`, or set a local account `NAME` if you have multiple Ente accounts configured.
- **Fetch website icons for domain issuers** (`FETCH_WEBSITE_ICONS`): Enabled by default; downloads favicon icons via Ente's icon service (`icons.ente.com`) for public domain issuers that do not match Ente's bundled custom or Simple Icons catalogs (local/internal domains, IP addresses, and email addresses are never queried).

```bash
# Example output from `ente account list`
❯ ente account list
SELECTED  NAME              EMAIL             HOST                  LOGGED IN  ID
*         ente@example.com  ente@example.com  https://api.ente.com  auth       1111111111111111
```

---

## 📖 Usage Instructions

1. **Launch Alfred**

2. **Import Your Data**
   - To import your Ente Auth TOTP accounts, simply trigger the workflow by running **`ente import`** in Alfred.

3. **Search for an Ente Auth TOTP account**
   - To list all of your Ente Auth TOTP accounts, run `ente` in Alfred.
   - To search for a specific account, simply append a search string to the previous command.
     Example: `ente GitHub`
   - The search feature also supports loose search queries, matching words in the account name in any order.
      - For example "Docker Hub" will match with the queries "Docker Hub", "Hub", "Do Hu".

---

## 🛠 Local Development

### Install/Update Dependencies
To set up your local environment, run the following command to install or update the necessary dependencies:

```bash
poetry install --only=main
```

### Build the Alfred Workflow File
Once your environment is ready, use this command to build the workflow file:

```bash
python3 build.py
```

---

## Making it Better 🤝

Feel free to open issues or submit pull requests.

## Disclaimer

This project is not affiliated, associated, authorized, endorsed by, or in any way officially connected with Ente. The official Ente website can be found at https://ente.io. "Ente" as well as related names, marks, emblems and images are registered trademarks of their respective owners.
