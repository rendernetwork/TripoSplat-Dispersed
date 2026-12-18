# One-time Dispersed setup

Double-click **Run Dispersed.bat**. On the first launch, the setup window opens the [Dispersed Console](https://console.dispersed.com/keys) and lists the steps below. Sign in with your OTOY account in the browser. Dispersed uses its own API keys to authorize compute jobs.

1. Create a Compute Consumer API key in the Console, enable Compute Offers Read, and copy both key values when they appear.
2. Return to the setup window. Enter your public IPv4 address and the Dispersed public and secret keys when prompted. Setup masks the secret and verifies the connection and Compute Offers access without starting a job. You can also open **Set up Dispersed.bat** directly.
3. For future batches, put images in `inbox` and double-click **Run Dispersed.bat**. The launcher reads the saved credential for your Windows account and no browser sign-in is needed during the run.

Windows encrypts the secret with DPAPI in `%LOCALAPPDATA%\Dispersed Artist Toolkit\credentials.xml`. Use setup to enter credentials. The repository's `LICENSE` file describes the software terms.

If your public IPv4 changes, rerun setup with the new address. To replace an API key, run `& '.\Set up Dispersed.bat' -ReplaceKey` from PowerShell. Set up again when you move to a different computer or Windows account.
