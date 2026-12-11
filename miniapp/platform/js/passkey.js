// Вход владельца по passkey (WebAuthn). Криптографию выполняют браузер и аутентификатор устройства
// (Windows Hello, Touch ID, Android, ключ безопасности); сервер проверяет ответ библиотекой py_webauthn.
// Здесь — только перевод параметров между JSON сервера и ArrayBuffer браузера.
import { api, post } from "./core.js";

const b2a = (s) => { const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)); return Uint8Array.from(b, (c) => c.charCodeAt(0)).buffer; };
const a2b = (buf) => buf ? btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "") : null;

export const supported = () => !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);

export async function methods() {
  try { return await api("/api/auth/methods"); } catch { return { passkey: false, telegram: true }; }
}

function creationOptions(o) {
  return { ...o, challenge: b2a(o.challenge), user: { ...o.user, id: b2a(o.user.id) },
    excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: b2a(c.id) })) };
}
function requestOptions(o) {
  return { ...o, challenge: b2a(o.challenge), allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: b2a(c.id) })) };
}
function human(e) {
  if (e && e.name === "NotAllowedError") return "Отменено или время ожидания истекло.";
  if (e && e.name === "InvalidStateError") return "Этот passkey уже добавлен на этом устройстве.";
  if (e && e.name === "SecurityError") return "Браузер не разрешил passkey для этого адреса (нужен домен платформы по HTTPS).";
  return (e && e.message) || String(e);
}

/** Вход: браузер сам предлагает сохранённый passkey этого сайта. Возвращает ответ сервера (token, role). */
export async function login() {
  const { options } = await post("/api/auth/passkey/login/options", {});
  let c;
  try { c = await navigator.credentials.get({ publicKey: requestOptions(options) }); } catch (e) { throw new Error(human(e)); }
  const r = c.response;
  return post("/api/auth/passkey/login", { credential: { id: c.id, rawId: a2b(c.rawId), type: c.type,
    response: { clientDataJSON: a2b(r.clientDataJSON), authenticatorData: a2b(r.authenticatorData),
      signature: a2b(r.signature), userHandle: a2b(r.userHandle) } } });
}

/** Добавить passkey: из сессии владельца или по одноразовой ссылке с сервера (enrollToken). */
export async function register(label, enrollToken) {
  const extra = enrollToken ? { enroll_token: enrollToken } : {};
  const { options } = await post("/api/auth/passkey/register/options", extra);
  let c;
  try { c = await navigator.credentials.create({ publicKey: creationOptions(options) }); } catch (e) { throw new Error(human(e)); }
  const r = c.response;
  return post("/api/auth/passkey/register", { ...extra, label, credential: { id: c.id, rawId: a2b(c.rawId), type: c.type,
    response: { clientDataJSON: a2b(r.clientDataJSON), attestationObject: a2b(r.attestationObject),
      transports: r.getTransports ? r.getTransports() : [] } } });
}

export const recover = (code) => post("/api/auth/recovery", { code });

export function deviceLabel() {
  const ua = navigator.userAgent;
  const os = /Windows/.test(ua) ? "Windows" : /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iPhone/iPad" : /Mac/.test(ua) ? "Mac" : "устройство";
  return `${os}, ${new Date().toISOString().slice(0, 10)}`;
}
