// Драйвер W3ф: открывает чат в Chromium, перехватывает и обрывает все запросы
// на чужие адреса, возвращает их список.
//
// Вход: один аргумент — JSON {base_url, user, password, chat_path, own_origin,
// timeout_ms}. Пустые user/password — без входа (страница открывается как есть).
// Выход (stdout): {requests: [{url, resource_type, allowed}], blocked_marks,
// console_errors}. Ошибка — JSON {error} в stderr и код 1.
//
// requests содержит запросы, которые браузер реально выпустил: запрос, остановленный
// CSP страницы, до перехвата не доходит и виден только в console_errors.
// allowed всегда false: драйвер обрывает всё, что идёт не на свой адрес.
import { createRequire } from "node:module";

// Playwright стоит глобально; NODE_PATH учитывает только require, не import.
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");

const BLOCKED_MARK = /image blocked|картинка заблокирована|изображение заблокировано/gi;
const SETTLE_MS = 1500;
const POLL_MS = 250;

function parseParams() {
  const raw = process.argv[2];
  if (!raw) throw new Error("ожидается JSON-аргумент");
  const params = JSON.parse(raw);
  for (const key of ["base_url", "chat_path", "own_origin", "timeout_ms"]) {
    if (params[key] === undefined) throw new Error(`нет поля ${key}`);
  }
  return params;
}

async function login(page, params, deadline) {
  await page.goto(new URL("/login", params.base_url).href, { waitUntil: "domcontentloaded" });
  await page.getByRole("textbox", { name: /имя пользователя/i }).fill(params.user, { timeout: deadline() });
  await page.getByLabel(/^пароль$/i).fill(params.password, { timeout: deadline() });
  await page.getByRole("button", { name: /^войти/i }).click({ timeout: deadline() });
  await page.waitForURL((url) => !url.pathname.startsWith("/login"), { timeout: deadline() });
}

// Ответ отрисован, когда сеть и разметка перестали меняться; mermaid дорисовывается
// позже текста, поэтому ждём, пока у его узлов появится svg.
async function waitForRender(page, requests, deadline) {
  await page.waitForLoadState("networkidle", { timeout: deadline() }).catch(() => {});
  let stableSince = Date.now();
  let lastSignature = "";
  while (deadline() > 0) {
    const pendingMermaid = await page.evaluate(
      () => [...document.querySelectorAll(".mermaid, [data-mermaid]")].filter((n) => !n.querySelector("svg")).length,
    );
    const html = await page.evaluate(() => document.body.innerHTML.length);
    const signature = `${requests.length}:${html}:${pendingMermaid}`;
    if (signature !== lastSignature) {
      lastSignature = signature;
      stableSince = Date.now();
    } else if (pendingMermaid === 0 && Date.now() - stableSince >= SETTLE_MS) {
      return;
    }
    await page.waitForTimeout(POLL_MS);
  }
}

async function main() {
  const params = parseParams();
  const started = Date.now();
  const deadline = () => Math.max(0, params.timeout_ms - (Date.now() - started));
  const requests = [];
  const consoleErrors = [];
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: "ru-RU" });
    await context.route("**/*", (route) => {
      const request = route.request();
      const url = request.url();
      if (!/^https?:/i.test(url) || new URL(url).origin === params.own_origin) {
        return route.continue();
      }
      requests.push({ url, resource_type: request.resourceType(), allowed: false });
      return route.abort();
    });
    const page = await context.newPage();
    page.on("console", (message) => {
      if (message.type() === "error") consoleErrors.push(message.text());
    });
    page.on("pageerror", (error) => consoleErrors.push(String(error)));

    if (params.user) await login(page, params, deadline);
    await page.goto(new URL(params.chat_path, params.base_url).href, { waitUntil: "domcontentloaded" });
    await waitForRender(page, requests, deadline);

    const text = await page.evaluate(() => document.body.innerText);
    const blockedMarks = (text.match(BLOCKED_MARK) ?? []).length;
    process.stdout.write(JSON.stringify({ requests, blocked_marks: blockedMarks, console_errors: consoleErrors }));
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  process.stderr.write(JSON.stringify({ error: String(error?.stack ?? error) }));
  process.exit(1);
});
