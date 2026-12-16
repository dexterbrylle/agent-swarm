// Each half flows toward the bee. Sample the same wave for the lines and their particles.
const stage = document.querySelector('.flight');
const canvas = stage.querySelector('canvas');
const ctx = canvas.getContext('2d');
const motion = document.querySelector('#motion');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
let playing = !reduced.matches;
let visible = true;
let frame, previous, elapsed = 0;
let width, height, gap, reach, scale, paints;
let seed = 32;
function random() {
  seed = (Math.imul(1664525, seed) + 1013904223) >>> 0;
  return seed / 4294967296;
}

const streams = [-1, 1].map(side => ({
  side,
  particles: Array.from({length: 1150}, (_, i) => ({
    offset: random(), speed: 0.045 + random() * 0.095,
    band: i % 3, strand: random() - .5,
    spread: (random() - .5) * (i < 800 ? 17 : 130),
    radius: i % 23 ? .5 + random() * 1.1 : 2.1 + random() * 1.3,
    alpha: .26 + random() * .72
  }))
}));

function resize() {
  width = stage.clientWidth;
  height = stage.clientHeight;
  gap = stage.querySelector('svg').clientWidth * .42;
  reach = width / 2 - gap;
  scale = Math.min(1, Math.sqrt(reach / 520), height / 268);
  const dpi = Math.min(devicePixelRatio, 2);
  canvas.width = Math.round(width * dpi);
  canvas.height = Math.round(height * dpi);
  ctx.setTransform(dpi, 0, 0, dpi, width * dpi / 2, height * dpi / 2);
  paints = [['#b544db','#ff466c','#fa7840'], ['#693bf0','#296dff','#24bafb']].map(colors => {
    const paint = ctx.createLinearGradient(gap, 0, gap + reach, 0);
    colors.forEach((color,i) => paint.addColorStop(i/2, color));
    return paint;
  });
  draw();
}

function wave(x, band, strand, time) {
  const phase = x * 6.4 + band * 1.6 + strand * 1.55 + .52 * Math.sin(time * .74 + band);
  const width = 1 - Math.exp(-x * 4);
  return scale * (12 + width * (Math.sin(phase) * (39 + x * 25)
    + 13 * Math.sin(x * 10 + time + band) + strand * 56) - x * 18);
}

function draw() {
  ctx.clearRect(-width/2, -height/2, width, height);
  streams.forEach(({side, particles}, i) => {
    ctx.save();
    ctx.scale(side, 1);
    ctx.strokeStyle = ctx.fillStyle = paints[i];
    const t = elapsed + i * .85;
    ctx.globalAlpha = .16;
    ctx.lineWidth = .75;
    for (let band = 0; band < 3; band++) {
      for (let j = -5; j <= 5; j++) {
        ctx.beginPath();
        for (let step = 0; step <= 90; step++) {
          const u = step/90;
          ctx.lineTo(gap + u * reach, wave(u, band, j/10, t));
        }
        ctx.stroke();
      }
    }
    const count = Math.min(particles.length, Math.ceil(reach * 1.9 + 180));
    for (let n = 0; n < count; n++) {
      const p = particles[Math.floor(n * particles.length / count)];
      const u = 1 - (p.offset + elapsed * p.speed) % 1;
      const x = gap + u * reach;
      const y = wave(u, p.band, p.strand, t) + p.spread * scale * (.25 + u);
      const r = p.radius * (.55 + scale * .45);
      ctx.globalAlpha = p.alpha * Math.min(1, u * 6);
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  });
}

function animate(now) {
  if (now - previous >= 1000 / 32) {
    elapsed += Math.min(now - previous, 80) / 1000;
    previous = now;
    draw();
  }
  frame = requestAnimationFrame(animate);
}

function sync() {
  cancelAnimationFrame(frame);
  const active = playing && visible && !document.hidden;
  stage.classList.toggle('flying', active);
  motion.setAttribute('aria-label', playing ? 'Pause animation' : 'Play animation');
  if (active) {
    previous = performance.now();
    frame = requestAnimationFrame(animate);
  }
}
motion.hidden = false;
motion.addEventListener('click', () => { playing = !playing; sync(); });
reduced.addEventListener('change', () => { playing = !reduced.matches; sync(); });
document.addEventListener('visibilitychange', sync);
new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; sync(); }).observe(stage);
new ResizeObserver(resize).observe(stage);
resize();
sync();

const steps = document.querySelector('.steps');
new IntersectionObserver(([entry], observer) => {
  if (!entry.isIntersecting) return;
  if (playing) steps.classList.add('tracing');
  observer.disconnect();
}, {threshold: .2}).observe(steps);
