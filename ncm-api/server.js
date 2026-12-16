const { serveNcmApi } = require("@neteasecloudmusicapienhanced/api");

const port = Number(process.env.NCM_API_PORT || process.env.PORT || 3000);
const host = process.env.NCM_API_HOST || "127.0.0.1";

serveNcmApi({
  port,
  host,
  checkVersion: false,
})
  .then(() => {
    console.log(`[ncm-api] Built-in NetEase API listening on http://${host}:${port}`);
  })
  .catch((err) => {
    console.error("[ncm-api] Failed to start:", err);
    process.exit(1);
  });
