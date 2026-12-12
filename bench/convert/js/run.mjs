// Mozilla Readability and Defuddle for the converter bake-off.
//
// stdin:  {"mode": "readability" | "defuddle", "repeat": N, "pages": [{"id", "url", "html"}]}
// stdout: {"<id>": {"out": "...", "seconds": [N timings], "error": ""}}
//
// readability returns the article HTML (Python converts it to Markdown);
// defuddle returns Markdown. Each timing includes parsing the page with jsdom.
// One untimed warm-up run per page comes first.

import { Readability } from "@mozilla/readability";
import { Defuddle } from "defuddle/node";
import { JSDOM, VirtualConsole } from "jsdom";

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return Buffer.concat(chunks).toString("utf8");
}

function dom(html, url) {
  // A silent console: page scripts never run, but jsdom reports CSS it cannot parse.
  return new JSDOM(html, { url, virtualConsole: new VirtualConsole() });
}

async function once(mode, page) {
  const d = dom(page.html, page.url);
  if (mode === "readability") {
    const article = new Readability(d.window.document).parse();
    return article?.content ?? "";
  }
  const result = await Defuddle(d, page.url, { markdown: true });
  return result?.content ?? "";
}

const input = JSON.parse(await readStdin());
const out = {};
for (const page of input.pages) {
  const res = { out: "", seconds: [], error: "" };
  try {
    res.out = await once(input.mode, page);
    for (let i = 0; i < input.repeat; i++) {
      const t0 = process.hrtime.bigint();
      res.out = await once(input.mode, page);
      res.seconds.push(Number(process.hrtime.bigint() - t0) / 1e9);
    }
  } catch (err) {
    res.error = String(err?.message ?? err).slice(0, 300);
  }
  out[page.id] = res;
}
process.stdout.write(JSON.stringify(out));
