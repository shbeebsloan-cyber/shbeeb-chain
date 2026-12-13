// Background for the AI page: slowly drifting dots that link up when close, like a network. Pauses when the tab
// is hidden and stays still for people who ask for reduced motion.
(function () {
  var c = document.getElementById("dots");
  if (!c || !c.getContext) return;
  var g = c.getContext("2d"), dpr = Math.min(window.devicePixelRatio || 1, 2), W = 0, H = 0, P = [];
  var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var mouse = { x: -1e4, y: -1e4 };
  function size() {
    W = window.innerWidth; H = window.innerHeight;
    c.width = W * dpr; c.height = H * dpr; g.setTransform(dpr, 0, 0, dpr, 0, 0);
    var n = Math.round(Math.min(140, W * H / 11000));
    while (P.length < n) P.push({ x: Math.random() * W, y: Math.random() * H, vx: (Math.random() - .5) * .25,
      vy: (Math.random() - .5) * .25, r: Math.random() * 1.6 + .6, h: Math.random() < .5 ? "94,234,212" : Math.random() < .5 ? "167,139,250" : "34,211,238" });
    P.length = n;
  }
  function frame() {
    g.clearRect(0, 0, W, H);
    var i, j, a, b, dx, dy, d, L = 130;
    for (i = 0; i < P.length; i++) {
      a = P[i];
      if (!still) {
        a.x += a.vx; a.y += a.vy;
        dx = a.x - mouse.x; dy = a.y - mouse.y; d = dx * dx + dy * dy;
        if (d < 14400) { a.x += dx / 120; a.y += dy / 120; }
        if (a.x < -10) a.x = W + 10; else if (a.x > W + 10) a.x = -10;
        if (a.y < -10) a.y = H + 10; else if (a.y > H + 10) a.y = -10;
      }
      for (j = i + 1; j < P.length; j++) {
        b = P[j]; dx = a.x - b.x; dy = a.y - b.y; d = dx * dx + dy * dy;
        if (d < L * L) {
          g.strokeStyle = "rgba(" + a.h + "," + (0.16 * (1 - Math.sqrt(d) / L)).toFixed(3) + ")";
          g.lineWidth = 1; g.beginPath(); g.moveTo(a.x, a.y); g.lineTo(b.x, b.y); g.stroke();
        }
      }
    }
    for (i = 0; i < P.length; i++) {
      a = P[i];
      g.fillStyle = "rgba(" + a.h + ",.85)"; g.shadowColor = "rgba(" + a.h + ",.9)"; g.shadowBlur = 8;
      g.beginPath(); g.arc(a.x, a.y, a.r, 0, 6.283); g.fill();
    }
    g.shadowBlur = 0;
    if (!still && !document.hidden) requestAnimationFrame(frame);
  }
  window.addEventListener("resize", function () { size(); if (still) frame(); });
  window.addEventListener("mousemove", function (e) { mouse.x = e.clientX; mouse.y = e.clientY; }, { passive: true });
  document.addEventListener("visibilitychange", function () { if (!document.hidden && !still) requestAnimationFrame(frame); });
  size(); frame();
})();
