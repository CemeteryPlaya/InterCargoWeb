/* Праздничная тема: украшения страницы.
 * Настройки — JSON из шаблона `shared/holiday_theme.html` (<script id="holiday-theme">):
 *   effect:  'none' | 'snow' | 'custom'   — падающий эффект (custom — своя картинка effectImage)
 *   density: 'low' | 'mid' | 'high'       — 16 / 32 / 56 частиц (×0,55 на телефоне)
 *   garland: гирлянда по верхнему краю экрана; drift: сугроб на верхней панели;
 *   wreaths: венки под верхней панелью по краям;
 *   logo:    'none' | 'hat' | 'custom'    — украшение логотипа (custom — своя картинка logoImage)
 *   effectImage / logoImage — абсолютные URL своих картинок; mediaUrl — MEDIA_URL сайта.
 * Плашку рисует сервер (`shared/holiday_banner.html`); здесь — только крестик закрытия.
 * Анимации выключаются при prefers-reduced-motion. Украшения не перехватывают клики (pointer-events:none).
 */
(function () {
  // Повторный запуск (скрипт подключён дважды и т.п.) не дублирует украшения и обработчики.
  var root = document.documentElement;
  if (root.dataset.holidayInit) return;
  root.dataset.holidayInit = '1';

  // ── Крестик серверной плашки: cookie до закрытия браузера, ключ — из разметки ──
  var banner = document.getElementById('holiday-banner');
  if (banner) {
    var closeBtn = banner.querySelector('[data-holiday-banner-close]');
    if (closeBtn) {
      closeBtn.addEventListener('click', function () {
        var key = banner.dataset.holidayBannerKey || '';
        document.cookie = 'holiday_banner_closed=' + key + '; path=/; SameSite=Lax';
        banner.remove();
      });
    }
  }

  var el = document.getElementById('holiday-theme');
  if (!el) return;
  var C;
  try { C = JSON.parse(el.textContent); } catch (e) { return; }
  if (!C || typeof C !== 'object') return;

  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  var mobile = window.innerWidth < 768;
  var seed = 7;
  function rnd() { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; }

  // Своя картинка — только из MEDIA_URL сайта; иначе null.
  function safeUrl(u) {
    var m = C.mediaUrl;
    return (typeof u === 'string' && typeof m === 'string' && m && u.indexOf(m) === 0) ? u : null;
  }

  // ── Верхняя панель: ищется ДО создания своих слоёв, чтобы они не попали в кандидаты ──
  function height(node) { return node.getBoundingClientRect().height; }
  function ownDecor(node) { return /(^|\s)hd-/.test(node.getAttribute('class') || ''); }
  function findTopbar() {
    var marked = document.querySelectorAll('[data-holiday-topbar]');
    for (var i = 0; i < marked.length; i++) if (height(marked[i]) > 0) return marked[i];
    var bannerBottom = banner && banner.isConnected ? banner.getBoundingClientRect().bottom : 0;
    var cands = [document.querySelector('header.ic-header')]
      .concat([].slice.call(document.querySelectorAll('.sticky.top-0, .fixed.top-0')));
    for (var j = 0; j < cands.length; j++) {
      var c = cands[j];
      if (!c || ownDecor(c)) continue;
      var r = c.getBoundingClientRect();
      // max(…, 0): страница открыта прокрученной ниже плашки — её bottom < 0, а панель прилипла к top 0.
      if (r.height > 0 && r.height < 140 && r.top < Math.max(bannerBottom, 0) + 4) return c;
    }
    return null;
  }
  var header = findTopbar();

  var css = [
    '.hd-layer{position:fixed;inset:0;pointer-events:none;z-index:45;overflow:hidden}',
    '.hd-p{position:absolute;top:-6vh;will-change:transform;animation:hd-fall linear infinite;line-height:1;user-select:none}',
    'img.hd-p{display:block;height:auto;object-fit:contain}',
    '.hd-snow{color:#bcd3ea;text-shadow:0 0 2px rgba(100,140,190,.35)}',
    'html.theme-dark .hd-snow{color:#fff;text-shadow:none;opacity:.85}',
    '@keyframes hd-fall{0%{transform:translate3d(0,0,0) rotate(0)}50%{transform:translate3d(var(--sway),55vh,0) rotate(180deg)}100%{transform:translate3d(0,112vh,0) rotate(360deg)}}',
    '.hd-garland{position:fixed;left:0;right:0;top:0;height:26px;pointer-events:none;z-index:60;' +
      'background-repeat:repeat-x;background-size:72px 26px}',
    '.hd-bulb{animation:hd-blink 2.4s ease-in-out infinite}',
    '@keyframes hd-blink{0%,100%{opacity:1}50%{opacity:.45}}',
    '.hd-drift{position:absolute;left:0;right:0;bottom:-13px;height:16px;pointer-events:none;z-index:1;' +
      'filter:drop-shadow(0 2px 1.5px rgba(90,130,180,.28))}',
    'html.theme-dark .hd-drift{filter:drop-shadow(0 2px 2px rgba(0,0,0,.6))}',
    '.hd-logo{position:relative;display:inline-block}',
    '.hd-logo{flex-shrink:0}',
    '.hd-hat{position:absolute;left:-14%;top:-24%;width:58%;transform:rotate(-18deg);pointer-events:none}',
    'img.hd-hat{height:auto;max-width:none;object-fit:contain}',
    '.hd-wreath{position:absolute;top:100%;width:60px;pointer-events:none;z-index:2;' +
      'filter:drop-shadow(0 3px 3px rgba(20,40,20,.25));transform-origin:50% 0;animation:hd-sway 6s ease-in-out infinite}',
    '.hd-wreath.l{left:22px}.hd-wreath.r{right:22px;animation-delay:-3s}',
    '@keyframes hd-sway{0%,100%{transform:rotate(-2.5deg)}50%{transform:rotate(2.5deg)}}',
    '@media (max-width:767px){.hd-wreath{width:40px}.hd-wreath.l{left:8px}.hd-wreath.r{right:8px}}',
    '@media (prefers-reduced-motion:reduce){.hd-wreath{animation:none}}',
    '@media (prefers-reduced-motion:reduce){.hd-p,.hd-bulb{animation:none}}'
  ].join('');
  var st = document.createElement('style');
  st.textContent = css;
  document.head.appendChild(st);

  // ── Падающий эффект (при reduce частицы не создаются) ──
  var effectUrl = C.effect === 'custom' ? safeUrl(C.effectImage) : null;
  if (!reduce && (C.effect === 'snow' || effectUrl)) {
    var n = { low: 16, mid: 32, high: 56 }[C.density] || 32;
    if (mobile) n = Math.round(n * 0.55);
    var glyph = ['❄', '❅', '•', '•'];
    var layer = document.createElement('div');
    layer.className = 'hd-layer';
    layer.setAttribute('aria-hidden', 'true');
    for (var i = 0; i < n; i++) {
      var p;
      if (effectUrl) {
        p = document.createElement('img');
        p.className = 'hd-p';
        p.alt = '';
        p.decoding = 'async';
        p.src = effectUrl;
        p.style.width = (16 + rnd() * 12).toFixed(1) + 'px';
      } else {
        p = document.createElement('span');
        p.className = 'hd-p hd-snow';
        p.textContent = glyph[Math.floor(rnd() * glyph.length)];
        p.style.fontSize = (p.textContent === '•' ? 10 + rnd() * 8 : 9 + rnd() * 9) + 'px';
      }
      var dur = 9 + rnd() * 12;
      p.style.left = (rnd() * 100) + 'vw';
      p.style.opacity = (0.55 + rnd() * 0.45).toFixed(2);
      p.style.animationDuration = dur.toFixed(1) + 's';
      p.style.animationDelay = (-rnd() * dur).toFixed(1) + 's';
      p.style.setProperty('--sway', ((rnd() - 0.5) * 80).toFixed(0) + 'px');
      layer.appendChild(p);
    }
    document.body.appendChild(layer);
  }

  // Работа при повороте и смене размера экрана — один общий обработчик с задержкой 200 мс (в конце файла).
  var resizeJobs = [];

  // ── Гирлянда: строится по ширине экрана, пересобирается при повороте и смене размера ──
  if (C.garland) {
    var g = document.createElement('div');
    g.className = 'hd-garland';
    g.setAttribute('aria-hidden', 'true');
    var builtWidth = -1;
    var buildGarland = function () {
      var w = window.innerWidth;
      if (w === builtWidth) return;
      builtWidth = w;
      var cols = ['#f56565', '#f6e05e', '#68d391', '#63b3ed'];
      var step = 72, svg = '';
      for (var x = 0, k = 0; x < w + step; x += step, k++) {
        svg += '<path d="M' + x + ' 2 Q' + (x + step / 2) + ' 16 ' + (x + step) + ' 2" stroke="#4a5568" stroke-width="1.4" fill="none"/>';
        var bx = x + step / 2, c = cols[k % 4];
        svg += '<g class="hd-bulb" style="animation-delay:' + (-(k % 4) * 0.6) + 's">' +
          '<rect x="' + (bx - 2.5) + '" y="8.5" width="5" height="4" rx="1" fill="#2d3748"/>' +
          '<ellipse cx="' + bx + '" cy="17" rx="4.6" ry="6.4" fill="' + c + '"/>' +
          '<ellipse cx="' + (bx - 1.4) + '" cy="15" rx="1.3" ry="2.2" fill="#fff" opacity=".55"/></g>';
      }
      // Только постоянная разметка скрипта: числа и цвета отсюда, данных из настроек нет.
      g.innerHTML = '<svg width="100%" height="26" xmlns="http://www.w3.org/2000/svg" style="overflow:visible;filter:drop-shadow(0 0 3px rgba(255,220,120,.55))">' + svg + '</svg>';
    };
    buildGarland();
    document.body.appendChild(g);
    resizeJobs.push(buildGarland);
  }

  // ── Сугроб на верхней панели ──
  if (C.drift && header) {
    if (getComputedStyle(header).position === 'static') header.style.position = 'relative';
    var d = document.createElement('div');
    d.className = 'hd-drift';
    d.setAttribute('aria-hidden', 'true');
    d.innerHTML = '<svg width="100%" height="16" preserveAspectRatio="none" viewBox="0 0 400 16" xmlns="http://www.w3.org/2000/svg">' +
      '<path d="M0 0H400V6C380 14 360 9 340 12S300 6 280 11 240 15 220 9 180 13 160 8 120 14 100 10 60 6 40 12 10 9 0 11Z" fill="#fff"/></svg>';
    header.appendChild(d);
  }

  // ── Венки под верхней панелью ──
  if (C.wreaths && header) {
    if (getComputedStyle(header).position === 'static') header.style.position = 'relative';
    var cx = 32, cy = 46, R = 19, w2 = '';
    var greens = ['#1f5130', '#2e6e3e', '#3f8a4c', '#28603a'];
    for (var q = 0; q < 30; q++) {
      var ang = q / 30 * Math.PI * 2, rr = R + ((q % 3) - 1) * 2.6;
      var px = cx + rr * Math.cos(ang), py = cy + rr * Math.sin(ang);
      var rot = ang * 180 / Math.PI + 90 + ((q % 2) ? 28 : -28);
      w2 += '<ellipse cx="' + px.toFixed(1) + '" cy="' + py.toFixed(1) + '" rx="8" ry="3.4" fill="' + greens[q % 4] +
        '" transform="rotate(' + rot.toFixed(0) + ' ' + px.toFixed(1) + ' ' + py.toFixed(1) + ')"/>';
    }
    [[0.35, '#d42a2a'], [0.9, '#e6b422'], [1.55, '#d42a2a'], [2.2, '#d42a2a'], [2.75, '#e6b422'], [3.5, '#d42a2a'],
     [4.05, '#d42a2a'], [5.3, '#e6b422'], [5.85, '#d42a2a']].forEach(function (b) {
      var bx = cx + (R + 1) * Math.cos(b[0]), by = cy + (R + 1) * Math.sin(b[0]);
      w2 += '<circle cx="' + bx.toFixed(1) + '" cy="' + by.toFixed(1) + '" r="2.6" fill="' + b[1] + '"/>' +
        '<circle cx="' + (bx - .8).toFixed(1) + '" cy="' + (by - .8).toFixed(1) + '" r=".8" fill="#fff" opacity=".7"/>';
    });
    var wreathSvg = '<svg viewBox="0 0 64 72" xmlns="http://www.w3.org/2000/svg">' +
      '<rect x="31" y="0" width="2" height="24" fill="#b51f1f"/>' + w2 +
      '<path d="M32 27 C24 18 15 21 18 28 C20 32 27 30 32 27Z" fill="#d42a2a"/>' +
      '<path d="M32 27 C40 18 49 21 46 28 C44 32 37 30 32 27Z" fill="#d42a2a"/>' +
      '<path d="M30 28 L24 41 L28 39 L29.5 43 L32 29Z" fill="#b51f1f"/>' +
      '<path d="M34 28 L40 41 L36 39 L34.5 43 L32 29Z" fill="#b51f1f"/>' +
      '<circle cx="32" cy="27.5" r="3.4" fill="#b51f1f"/></svg>';
    // Венок не должен закрывать текст или кнопки: если под ним что-то читаемое — этот венок убирается.
    var wreathBlocked = function (wr) {
      var r = wr.getBoundingClientRect(), hit = false;
      [[.5, .45], [.25, .7], [.75, .7], [.5, .95], [.2, .45], [.8, .45]].forEach(function (f) {
        if (hit) return;
        var under = document.elementsFromPoint(r.left + r.width * f[0], r.top + r.height * f[1]);
        for (var u = 0; u < under.length; u++) {
          var node = under[u];
          if (wr.contains(node) || node.closest('.hd-layer,.hd-garland,.hd-drift,.hd-wreath')) continue;
          if (node.matches('a,button,input,select,textarea,label,h1,h2,h3,h4,h5,h6,p,li,td,th,img,svg') ||
              [].some.call(node.childNodes, function (ch) { return ch.nodeType === 3 && ch.textContent.trim(); })) hit = true;
          break;
        }
      });
      return hit;
    };
    var wreaths = [];
    ['l', 'r'].forEach(function (side) {
      var wr = document.createElement('div');
      wr.className = 'hd-wreath ' + side;
      wr.setAttribute('aria-hidden', 'true');
      wr.innerHTML = wreathSvg;
      header.appendChild(wr);
      if (wreathBlocked(wr)) wr.remove();
      else wreaths.push(wr);
    });
    // После поворота/смены размера текст мог оказаться под венком — проверка ещё раз (только убирает).
    resizeJobs.push(function () {
      wreaths = wreaths.filter(function (wr) {
        if (wr.isConnected && !wreathBlocked(wr)) return true;
        wr.remove();
        return false;
      });
    });
  }

  // ── Украшение логотипа: только размеченные [data-holiday-logo] ──
  var logoUrl = C.logo === 'custom' ? safeUrl(C.logoImage) : null;
  if (C.logo === 'hat' || logoUrl) {
    var hatSvg = '<svg class="hd-hat" viewBox="0 0 64 56" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
      '<path d="M8 44C14 22 30 6 50 8c6 1 8 8 6 16-6-6-12-7-16-3-6 6-6 15-6 23Z" fill="#d42a2a"/>' +
      '<path d="M8 44C14 22 30 6 50 8c-8 4-16 14-20 36Z" fill="#b51f1f" opacity=".6"/>' +
      '<rect x="2" y="40" width="40" height="11" rx="5.5" fill="#fff" stroke="#e2e8f0"/>' +
      '<circle cx="56" cy="27" r="6.5" fill="#fff" stroke="#e2e8f0"/></svg>';
    var logos = document.querySelectorAll('[data-holiday-logo]');
    for (var j = 0; j < logos.length; j++) {
      var logo = logos[j];
      if (logo.parentNode.tagName !== 'A') {  // логотип без ссылки — оборачиваем, чтобы не сдвинуть соседей
        var wrap = document.createElement('span');
        logo.parentNode.insertBefore(wrap, logo);
        wrap.appendChild(logo);
        wrap.style.marginRight = getComputedStyle(logo).marginRight;
        logo.style.marginRight = '0';
      }
      var a = logo.parentNode;
      if (a.classList.contains('hd-logo')) continue;
      a.classList.add('hd-logo');
      if (logoUrl) {
        var img = document.createElement('img');
        img.className = 'hd-hat';
        img.alt = '';
        img.setAttribute('aria-hidden', 'true');
        img.src = logoUrl;
        a.appendChild(img);
      } else {
        a.insertAdjacentHTML('beforeend', hatSvg);
      }
    }
  }

  // ── Поворот и смена размера: гирлянда по новой ширине, повторная проверка венков ──
  if (resizeJobs.length) {
    var resizeTimer = null;
    var onResize = function () {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(function () {
        for (var k = 0; k < resizeJobs.length; k++) resizeJobs[k]();
      }, 200);
    };
    window.addEventListener('resize', onResize);
    window.addEventListener('orientationchange', onResize);
    // Шрифты и картинки догружаются после запуска и могут сдвинуть текст под венок —
    // ещё по одному прогону тем же отложенным обработчиком.
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(onResize);
    if (document.readyState === 'complete') onResize();
    else window.addEventListener('load', onResize, { once: true });
  }
})();
