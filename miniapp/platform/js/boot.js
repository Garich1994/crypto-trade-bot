// Раннее начало (до загрузки модулей): открытие внутри Telegram → совместимый режим /tg с теми же параметрами
// (Telegram передаёт данные входа в #tgWebAppData). Тема — та же, что у 3D Headquarters (localStorage cp.theme).
(function () {
  try {
    var h = location.hash || "", q = location.search || "";
    if (/tgWebApp(Data|Platform|Version)/.test(h) || /tgWebApp/.test(q) || window.TelegramWebviewProxy) {
      location.replace("/tg" + q + h);
      return;
    }
  } catch (e) { /* без доступа к location — остаёмся в платформе */ }
  try {
    var t = localStorage.getItem("cp.theme");
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  } catch (e) { /* хранилище недоступно */ }
})();
