# Remote access

By default Workgang binds to `127.0.0.1`, so only your own machine can reach it.

To check in from your phone, run it on all interfaces behind [Tailscale](https://tailscale.com/) or a similar private network:

```powershell
workgang serve --host 0.0.0.0
```

A token is generated and printed. Open the printed URL once and the browser remembers it. You can also pass your own with `--token`.

Don't expose Workgang directly to the internet. Anyone with the token can approve permissions and spend your budget. See [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md).
