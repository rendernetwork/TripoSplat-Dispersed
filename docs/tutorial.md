# Windows walkthrough

Start with one well-separated subject. A three-quarter angle with even lighting is a useful first test. A clean alpha channel can also help isolate the subject.

1. Double-click **Run Dispersed.bat** and follow the [one-time authentication steps](authentication.md). The first launch opens the official sign-in page and checks the connection without submitting a job. Later runs read the saved key on the same Windows account.
2. Copy one image into `inbox`. Open **Preview Inbox.bat** to verify the file and GPU selection settings. Run `Run Dispersed.bat -Quote` in a command prompt to list compatible GPU offers without starting a job.
3. Open **Run Dispersed.bat**. Watch for the GPU quote, job ID, upload, verified exports, and confirmed shutdown. Startup and transfer times vary. Fresh workers install the pinned runtime dependencies and fetch the pinned weights once. The launcher selects an available GPU configuration automatically and distributes independent images among the node's GPUs.
4. Open the batch folder in `output`. The PLY and SPLAT carry the Gaussian scene. The WebP is the processed image that went into the model. Originals with verified outputs move to `completed`. Images without verified exports are returned to `inbox` or held under `processing` if returning them would overwrite a file.
5. Open the PLY in a Gaussian splat viewer such as [SuperSplat](https://superspl.at/editor). Check the silhouette and rotate to the side and back. A single image leaves hidden surfaces to inference. Review the angles your shot needs.
6. Check that the job and worker are terminal. The Dispersed Console has the final charge. If the launcher was interrupted, use **Stop Dispersed.bat** or cancel from the Console.

## Preset

| Setting | Value |
| --- | --- |
| Gaussians | 393,216 |
| Guidance | 4.5 |
| Steps | 20 |
| Shift | 3.0 |
| Erosion radius | 1 |
| Seed | 42 |

## Troubleshooting

| What you see | What to do |
| --- | --- |
| Preview finds no images | Copy a supported file into `inbox`. |
| No compatible GPU available | The launcher checks live offers up to four times, waiting up to two minutes for capacity on each attempt. If all attempts fail, the images return to the inbox. Check live offers with `Run Dispersed.bat -Quote`. |
| Assignment timeout exceeded | Dispersed did not assign a worker before the timeout. The launcher confirms shutdown and automatically attempts a fresh configuration. The attempt log under `processing` records the reason. |
| Offer lookup returns HTTP 403 | Enable Compute Offers Read on the API key and rerun setup. |
| Worker starts but SSH fails | The launcher retries the connection, and retries transient read or upload failures. If it still fails, the console and failure report include the SSH error. Confirm shutdown before changing your public IPv4 in setup. A VPN or network change can change this address. |
| Some files came back | Read the worker log in `processing`. Fix or retry the items returned to `inbox`. |
| The PC disconnected mid-run | Check the job in the Console or run **Stop Dispersed.bat** after reconnecting. |
| The Console says Completed | Confirm the local exports too. The Console may mark a manually stopped job Completed. |
