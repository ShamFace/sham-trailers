# SHAM trailers

Downloads and trims trailers for SHAM, on your own computer. Needs Docker and SHAM (set up with SHAM Setup) on the same home network.

```
docker run -d --name sham-trailers --restart unless-stopped --network host \
  -v /path/to/a/folder/sham-trailers:/data ghcr.io/shamface/sham-trailers
```

Progress: http://<this computer>:8770. If it can't find SHAM, add `-e SHAM_DEVICE=<the TV's address>`.
