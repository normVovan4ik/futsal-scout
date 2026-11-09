// =============================================================================
// Futsal 2D Match Engine v2.0 (with Web Audio SFX & Voice Commentary)
// Интерактивный графический 2D-движок футзального матча (Canvas HTML5)
// Поддерживает:
// 1. Уличную коробку Панна-дуэлей 1х1 (Panna Cage Arena)
// 2. Официальный футзальный паркет 5х5 (Futsal 5v5 Arena Showdown)
// 3. Звуковые эффекты на Web Audio API (свисток, удары с пыра, штанги, сэйвы, сирена, рев зала)
// 4. Голосовой русский комментатор матча (SpeechSynthesis с футзальным сленгом)
// =============================================================================

(function () {
  // ---------------------------------------------------------------------------
  // МОДУЛЬ ЗВУКА И ГОЛОСОВОГО КОММЕНТАТОРА (FutsalAudio)
  // ---------------------------------------------------------------------------
  const FutsalAudio = {
    ctx: null,
    isMuted: false,
    selectedVoice: null,

    phrases: {
      kickoff: [
        "Свисток дан, матч начался! Поехали!",
        "Мяч в игре! Смотрим футзал высшей пробы.",
        "Погнали! На паркете жара с первых секунд!"
      ],
      panna_knockout: [
        "Ой-ой-ой! В домик! Чистая панна, это же нокаут!",
        "Между ног прокинул! Убирай в буфет, парень на лопатках!",
        "Какая красота! Пробросил между ног на противоходе!",
        "Панна! Вот это футзальный скилл, чистый восторг!"
      ],
      panna_draw: [
        "Плотная стойка в обороне, между ног не пустил!",
        "Грамотно перекрыл домик, боевая ничья в раунде."
      ],
      micro_goal: [
        "С пыра точно в угол микро-ворот!",
        "Заколачивает низом, отличный выстрел!",
        "Филигранное попадание в ворота!"
      ],
      cage_wall: [
        "Жёсткая борьба у сетки клетки, плечо в плечо!",
        "Корпус поставил, мяч прижал подошвой, выцарапал очко!"
      ],
      attack: [
        "Опасная контратака, плотный удар!",
        "Разгоняют атаку по бровке, передача под удар!",
        "Пристрелка по воротам с дистанции!"
      ],
      goal: [
        "ГО-О-ОЛ! Какая пушка страшная прямо в девятку!",
        "ГО-О-ОЛ! Раскатали до верного, замыкание на дальней штанге!",
        "Голешник! С носка в самый угол, без шансов!",
        "Вынимай из сетки! Мяч в воротах!"
      ],
      save: [
        "Вот это сэйвище! В шпагате достаёт на ленточке!",
        "Вратарь — стена! Мёртвый мяч потащил на угловой!",
        "Блестящая реакция голкипера, аплодисменты зала!"
      ],
      foul: [
        "Судья, свисти! Жёсткий стык в центре, это фол!",
        "Срыв быстрой контратаки, опасный фол на паркете!",
        "По ногам досталось, арбитр предупреждает игрока."
      ],
      double_penalty: [
        "Шестой командный фол! Десятиметровый дабл-пенальти без стенки!",
        "Один на один с десяти метров! Нервы на пределе!"
      ],
      flying_gk: [
        "Ва-банк! Вратаря сняли, манишку надели — пошёл пятый полевой!",
        "Численное большинство пять в четыре! Начинается штурм!"
      ],
      halftime: [
        "Свисток на перерыв! Пора попить водички и перевести дух.",
        "Первый тайм позади, равная и плотная игра."
      ],
      fulltime: [
        "Финальная сирена! Какой матч, аплодисменты залу!",
        "Всё, свисток! Победная точка в сегодняшней битве на паркете!"
      ]
    },

    init() {
      if (typeof window !== "undefined" && window.speechSynthesis) {
        const load = () => {
          const voices = window.speechSynthesis.getVoices();
          this.selectedVoice = voices.find(v => v.lang.startsWith("ru")) || null;
        };
        load();
        if (window.speechSynthesis.onvoiceschanged !== undefined) {
          window.speechSynthesis.onvoiceschanged = load;
        }
      }
    },

    getAudioContext() {
      if (!this.ctx) {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) this.ctx = new AudioCtx();
      }
      if (this.ctx && this.ctx.state === "suspended") {
        this.ctx.resume();
      }
      return this.ctx;
    },

    toggleMute() {
      this.isMuted = !this.isMuted;
      if (this.isMuted && typeof window !== "undefined" && window.speechSynthesis) {
        window.speechSynthesis.cancel();
      }
      return this.isMuted;
    },

    // 1. Удар по футзальному мячу (глухой бас + щелчок обуви)
    playKick() {
      if (this.isMuted) return;
      const ctx = this.getAudioContext();
      if (!ctx) return;
      const t = ctx.currentTime;

      const osc = ctx.createOscillator();
      const gain = ctx.createGain();

      osc.type = "sine";
      osc.frequency.setValueAtTime(170, t);
      osc.frequency.exponentialRampToValueAtTime(36, t + 0.08);

      gain.gain.setValueAtTime(0.7, t);
      gain.gain.exponentialRampToValueAtTime(0.001, t + 0.09);

      osc.connect(gain);
      gain.connect(ctx.destination);

      osc.start(t);
      osc.stop(t + 0.09);
    },

    // 2. Свисток арбитра с эффектом дрожания горошины в камере (LFO vibrato)
    playWhistle(type = "single") {
      if (this.isMuted) return;
      const ctx = this.getAudioContext();
      if (!ctx) return;

      const playTone = (startOffset, dur) => {
        const t = ctx.currentTime + startOffset;
        const osc1 = ctx.createOscillator();
        const osc2 = ctx.createOscillator();
        const lfo = ctx.createOscillator();
        const lfoGain = ctx.createGain();
        const gain = ctx.createGain();

        osc1.type = "sine";
        osc2.type = "sine";
        osc1.frequency.value = 2550;
        osc2.frequency.value = 2890;

        lfo.frequency.value = 28;
        lfoGain.gain.value = 160;
        lfo.connect(osc1.frequency);
        lfo.connect(osc2.frequency);

        gain.gain.setValueAtTime(0, t);
        gain.gain.linearRampToValueAtTime(0.3, t + 0.02);
        gain.gain.setValueAtTime(0.3, t + dur - 0.03);
        gain.gain.linearRampToValueAtTime(0.001, t + dur);

        osc1.connect(gain);
        osc2.connect(gain);
        gain.connect(ctx.destination);

        lfo.start(t);
        osc1.start(t);
        osc2.start(t);
        lfo.stop(t + dur);
        osc1.stop(t + dur);
        osc2.stop(t + dur);
      };

      if (type === "single" || type === "kickoff") {
        playTone(0, 0.22);
      } else if (type === "foul") {
        playTone(0, 0.35);
      } else if (type === "double" || type === "halftime") {
        playTone(0, 0.18);
        playTone(0.24, 0.22);
      } else if (type === "triple" || type === "fulltime") {
        playTone(0, 0.16);
        playTone(0.22, 0.16);
        playTone(0.44, 0.38);
      }
    },

    // 3. Звон штанги / перекладины ворот
    playPostHit() {
      if (this.isMuted) return;
      const ctx = this.getAudioContext();
      if (!ctx) return;
      const t = ctx.currentTime;

      const osc1 = ctx.createOscillator();
      const osc2 = ctx.createOscillator();
      const gain = ctx.createGain();

      osc1.type = "triangle";
      osc2.type = "sine";
      osc1.frequency.setValueAtTime(1320, t);
      osc2.frequency.setValueAtTime(2640, t);

      gain.gain.setValueAtTime(0.5, t);
      gain.gain.exponentialRampToValueAtTime(0.001, t + 0.65);

      osc1.connect(gain);
      osc2.connect(gain);
      gain.connect(ctx.destination);

      osc1.start(t);
      osc2.start(t);
      osc1.stop(t + 0.65);
      osc2.stop(t + 0.65);
    },

    // 4. Сэйв голкипера
    playSave() {
      if (this.isMuted) return;
      this.playKick();
      const ctx = this.getAudioContext();
      if (!ctx) return;
      const t = ctx.currentTime;

      const bufferSize = ctx.sampleRate * 0.2;
      const buffer = ctx.createBuffer(1, bufferSize, ctx.sampleRate);
      const data = buffer.getChannelData(0);
      for (let i = 0; i < bufferSize; i++) {
        data[i] = Math.random() * 2 - 1;
      }
      const noise = ctx.createBufferSource();
      noise.buffer = buffer;

      const filter = ctx.createBiquadFilter();
      filter.type = "bandpass";
      filter.frequency.setValueAtTime(800, t);
      filter.Q.value = 3;

      const gain = ctx.createGain();
      gain.gain.setValueAtTime(0.25, t);
      gain.gain.exponentialRampToValueAtTime(0.001, t + 0.2);

      noise.connect(filter);
      filter.connect(gain);
      gain.connect(ctx.destination);

      noise.start(t);
      noise.stop(t + 0.2);
    },

    // 5. Рев трибун и празднование гола
    playGoalCheer() {
      if (this.isMuted) return;
      const ctx = this.getAudioContext();
      if (!ctx) return;
      const t = ctx.currentTime;

      // Сирена / Рожок арены
      const horn = ctx.createOscillator();
      const hornGain = ctx.createGain();
      horn.type = "sawtooth";
      horn.frequency.setValueAtTime(220, t);
      horn.frequency.setValueAtTime(277, t + 0.15);
      horn.frequency.setValueAtTime(330, t + 0.35);

      hornGain.gain.setValueAtTime(0.22, t);
      hornGain.gain.exponentialRampToValueAtTime(0.001, t + 0.7);
      horn.connect(hornGain);
      hornGain.connect(ctx.destination);
      horn.start(t);
      horn.stop(t + 0.7);

      // Шум ликующего зала
      const bufferSize = ctx.sampleRate * 1.5;
      const buffer = ctx.createBuffer(1, bufferSize, ctx.sampleRate);
      const data = buffer.getChannelData(0);
      for (let i = 0; i < bufferSize; i++) {
        data[i] = (Math.random() * 2 - 1) * 0.5;
      }
      const noise = ctx.createBufferSource();
      noise.buffer = buffer;

      const filter = ctx.createBiquadFilter();
      filter.type = "lowpass";
      filter.frequency.setValueAtTime(600, t);
      filter.frequency.linearRampToValueAtTime(1400, t + 0.4);
      filter.frequency.linearRampToValueAtTime(400, t + 1.5);

      const noiseGain = ctx.createGain();
      noiseGain.gain.setValueAtTime(0.05, t);
      noiseGain.gain.linearRampToValueAtTime(0.25, t + 0.3);
      noiseGain.gain.exponentialRampToValueAtTime(0.001, t + 1.5);

      noise.connect(filter);
      filter.connect(noiseGain);
      noiseGain.connect(ctx.destination);

      noise.start(t);
      noise.stop(t + 1.5);
    },

    // 6. Победная фанфара панны
    playPannaFanfare() {
      if (this.isMuted) return;
      const ctx = this.getAudioContext();
      if (!ctx) return;
      const t = ctx.currentTime;

      [261.6, 329.6, 392.0, 523.2, 659.2].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        const startTime = t + idx * 0.08;

        osc.type = "triangle";
        osc.frequency.value = freq;

        gain.gain.setValueAtTime(0.25, startTime);
        gain.gain.exponentialRampToValueAtTime(0.001, startTime + 0.4);

        osc.connect(gain);
        gain.connect(ctx.destination);

        osc.start(startTime);
        osc.stop(startTime + 0.4);
      });
    },

    // Голосовой комментатор
    commentate(type, extraName = "", priority = false) {
      if (this.isMuted) return;
      if (typeof window === "undefined" || !window.speechSynthesis) return;

      const list = this.phrases[type];
      if (!list || !list.length) return;

      let phrase = list[Math.floor(Math.random() * list.length)];
      if (extraName && (type === "goal" || type === "panna_knockout")) {
        const shortName = extraName.trim().split(" ")[0];
        phrase = `${shortName}! ` + phrase;
      }

      try {
        if (priority || type === "goal" || type === "panna_knockout") {
          window.speechSynthesis.cancel();
        } else if (window.speechSynthesis.speaking) {
          return;
        }

        const utt = new SpeechSynthesisUtterance(phrase);
        if (this.selectedVoice) {
          utt.voice = this.selectedVoice;
        }
        utt.lang = "ru-RU";
        utt.rate = 1.08;
        utt.pitch = 1.04;
        window.speechSynthesis.speak(utt);
      } catch (e) {
        console.warn("Speech error:", e);
      }
    }
  };

  FutsalAudio.init();

  // ---------------------------------------------------------------------------
  // ОБЩИЕ УТИЛИТЫ
  // ---------------------------------------------------------------------------
  const Futsal2D = {
    solo: null,
    team: null,
    audio: FutsalAudio
  };

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function dist(x1, y1, x2, y2) {
    return Math.hypot(x2 - x1, y2 - y1);
  }

  // ===========================================================================
  // 1. УЛИЧНАЯ КОРОБКА ПАННА-ДУЭЛИ 1 НА 1
  // ===========================================================================

  class PannaCageSimulation {
    constructor(canvas, p1, p2) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.p1Data = p1;
      this.p2Data = p2;

      this.speed = 1;
      this.isPaused = false;
      this.isSkipped = false;
      this.animId = null;

      this.width = 800;
      this.height = 450;
      this.resize();

      // Создаем бойцов 1х1
      this.f1 = {
        name: p1.name.split(" ")[0],
        fullName: p1.name,
        color: "#f59e0b",
        glow: "rgba(245, 158, 11, 0.6)",
        x: this.width * 0.32,
        y: this.height * 0.5,
        targetX: this.width * 0.32,
        targetY: this.height * 0.5,
        radius: 24,
        ovr: p1.ovr || 85,
        angle: 0,
        wobble: 0,
        isKnockedOut: false,
        isWinner: false,
        crownY: 0
      };

      this.f2 = {
        name: (p2?.name || "Дуэлянт 2").split(" ")[0],
        fullName: p2?.name || "Дуэлянт 2",
        color: "#06b6d4",
        glow: "rgba(6, 182, 212, 0.6)",
        x: this.width * 0.68,
        y: this.height * 0.5,
        targetX: this.width * 0.68,
        targetY: this.height * 0.5,
        radius: 24,
        ovr: p2.ovr || 84,
        angle: Math.PI,
        wobble: 0,
        isKnockedOut: false,
        isWinner: false,
        crownY: 0
      };

      // Мяч
      this.ball = {
        x: this.width * 0.5,
        y: this.height * 0.5,
        targetX: this.width * 0.5,
        targetY: this.height * 0.5,
        z: 0,
        radius: 7,
        trail: [],
        holder: null
      };

      this.particles = [];
      this.sparks = [];
      this.floatingText = null;

      window.addEventListener("resize", () => this.resize());
      this.startLoop();
    }

    checkResize() {
      if (!this.canvas) return;
      const rect = this.canvas.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        if (Math.abs(rect.width - this.lastWidth) > 1 || Math.abs(rect.height - this.lastHeight) > 1) {
          this.resize();
        }
      }
    }

    resize() {
      if (!this.canvas) return;
      const rect = this.canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const w = rect.width > 0 ? rect.width : 800;
      const h = rect.height > 0 ? rect.height : 450;
      this.lastWidth = rect.width;
      this.lastHeight = rect.height;
      this.canvas.width = w * dpr;
      this.canvas.height = h * dpr;
      this.ctx.resetTransform();
      this.ctx.scale(dpr, dpr);
      this.scaleX = w / this.width;
      this.scaleY = h / this.height;
    }

    startLoop() {
      const loop = () => {
        this.update();
        this.draw();
        this.animId = requestAnimationFrame(loop);
      };
      this.animId = requestAnimationFrame(loop);
    }

    stop() {
      if (this.animId) cancelAnimationFrame(this.animId);
    }

    update() {
      this.checkResize();
      if (this.isPaused) return;

      const rate = 0.08 * this.speed;

      [this.f1, this.f2].forEach(f => {
        f.x = lerp(f.x, f.targetX, rate);
        f.y = lerp(f.y, f.targetY, rate);
        if (f.wobble > 0) f.wobble -= 0.05 * this.speed;
      });

      this.ball.x = lerp(this.ball.x, this.ball.targetX, rate * 1.5);
      this.ball.y = lerp(this.ball.y, this.ball.targetY, rate * 1.5);

      if (dist(this.ball.x, this.ball.y, this.ball.targetX, this.ball.targetY) > 5) {
        this.ball.trail.push({ x: this.ball.x, y: this.ball.y, alpha: 0.8 });
      }
      for (let i = this.ball.trail.length - 1; i >= 0; i--) {
        this.ball.trail[i].alpha -= 0.05 * this.speed;
        if (this.ball.trail[i].alpha <= 0) this.ball.trail.splice(i, 1);
      }

      for (let i = this.particles.length - 1; i >= 0; i--) {
        const p = this.particles[i];
        p.x += p.vx * this.speed;
        p.y += p.vy * this.speed;
        p.alpha -= 0.02 * this.speed;
        if (p.alpha <= 0) this.particles.splice(i, 1);
      }

      if (this.floatingText) {
        this.floatingText.y -= 0.6 * this.speed;
        this.floatingText.scale = Math.min(1.2, this.floatingText.scale + 0.03 * this.speed);
        this.floatingText.alpha -= 0.015 * this.speed;
        if (this.floatingText.alpha <= 0) this.floatingText = null;
      }
    }

    draw() {
      const ctx = this.ctx;
      const w = this.width;
      const h = this.height;

      ctx.save();
      ctx.scale(this.scaleX, this.scaleY);

      // Фон: уличный асфальт/коробка
      ctx.fillStyle = "#090d16";
      ctx.fillRect(0, 0, w, h);

      // Сетка ограждения
      ctx.strokeStyle = "rgba(255, 255, 255, 0.03)";
      ctx.lineWidth = 1;
      const step = 25;
      for (let x = 0; x < w; x += step) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, h);
        ctx.stroke();
      }
      for (let y = 0; y < h; y += step) {
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(w, y);
        ctx.stroke();
      }

      // Ограждение коробки (неон)
      ctx.save();
      ctx.strokeStyle = "rgba(244, 63, 94, 0.4)";
      ctx.lineWidth = 4;
      ctx.shadowColor = "rgba(244, 63, 94, 0.5)";
      ctx.shadowBlur = 15;
      ctx.beginPath();
      ctx.roundRect(30, 25, w - 60, h - 50, 40);
      ctx.stroke();
      ctx.restore();

      // Центральный круг панны
      ctx.save();
      ctx.strokeStyle = "rgba(245, 158, 11, 0.35)";
      ctx.lineWidth = 2;
      ctx.setLineDash([8, 8]);
      ctx.beginPath();
      ctx.arc(w / 2, h / 2, 70, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.restore();

      // Центральная точка
      ctx.fillStyle = "rgba(245, 158, 11, 0.6)";
      ctx.beginPath();
      ctx.arc(w / 2, h / 2, 4, 0, Math.PI * 2);
      ctx.fill();

      // Микро-ворота слева
      ctx.fillStyle = "rgba(245, 158, 11, 0.25)";
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 3;
      ctx.strokeRect(18, h / 2 - 35, 16, 70);
      ctx.fillRect(18, h / 2 - 35, 16, 70);

      // Микро-ворота справа
      ctx.fillStyle = "rgba(6, 182, 212, 0.25)";
      ctx.strokeStyle = "#06b6d4";
      ctx.lineWidth = 3;
      ctx.strokeRect(w - 34, h / 2 - 35, 16, 70);
      ctx.fillRect(w - 34, h / 2 - 35, 16, 70);

      // След мяча
      this.ball.trail.forEach(t => {
        ctx.fillStyle = `rgba(255, 255, 255, ${t.alpha * 0.4})`;
        ctx.beginPath();
        ctx.arc(t.x, t.y, this.ball.radius * 0.8, 0, Math.PI * 2);
        ctx.fill();
      });

      // Мяч
      ctx.save();
      ctx.fillStyle = "rgba(0, 0, 0, 0.5)";
      ctx.beginPath();
      ctx.ellipse(this.ball.x, this.ball.y + 6, this.ball.radius * 1.1, this.ball.radius * 0.6, 0, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#ffffff";
      ctx.shadowColor = "#ffffff";
      ctx.shadowBlur = 8;
      ctx.beginPath();
      ctx.arc(this.ball.x, this.ball.y, this.ball.radius, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "#0f172a";
      ctx.lineWidth = 1.5;
      ctx.stroke();

      ctx.fillStyle = "#0f172a";
      ctx.beginPath();
      ctx.arc(this.ball.x - 2, this.ball.y - 2, 2, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      // Отрисовка бойцов
      this.drawFighter(this.f1);
      this.drawFighter(this.f2);

      // Частицы
      this.particles.forEach(p => {
        ctx.fillStyle = p.color;
        ctx.globalAlpha = p.alpha;
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.size, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1.0;
      });

      // Всплывающий текст действия
      if (this.floatingText) {
        ctx.save();
        ctx.translate(this.floatingText.x, this.floatingText.y);
        ctx.scale(this.floatingText.scale, this.floatingText.scale);
        ctx.font = "900 24px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = this.floatingText.color;
        ctx.shadowColor = this.floatingText.color;
        ctx.shadowBlur = 18;
        ctx.fillText(this.floatingText.text, 0, 0);
        ctx.restore();
      }

      ctx.restore();
    }

    drawFighter(f) {
      const ctx = this.ctx;
      ctx.save();
      ctx.translate(f.x + Math.sin(f.wobble * 8) * 4, f.y);

      ctx.fillStyle = "rgba(0, 0, 0, 0.6)";
      ctx.beginPath();
      ctx.ellipse(0, f.radius + 2, f.radius * 0.9, 8, 0, 0, Math.PI * 2);
      ctx.fill();

      ctx.shadowColor = f.glow;
      ctx.shadowBlur = 18;

      ctx.fillStyle = f.color;
      ctx.beginPath();
      ctx.arc(0, 0, f.radius, 0, Math.PI * 2);
      ctx.fill();

      ctx.shadowBlur = 0;
      ctx.fillStyle = "#0f172a";
      ctx.beginPath();
      ctx.arc(0, 0, f.radius - 3, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = f.color;
      ctx.font = "900 13px sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(f.ovr, 0, 1);

      if (f.isWinner) {
        ctx.font = "20px sans-serif";
        ctx.fillText("👑", 0, -f.radius - 14);
      }

      if (f.isKnockedOut) {
        ctx.font = "16px sans-serif";
        ctx.fillText("💫", 0, -f.radius - 12);
      }

      ctx.fillStyle = "rgba(15, 23, 42, 0.85)";
      ctx.strokeStyle = f.color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(-36, f.radius + 6, 72, 16, 5);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 9px sans-serif";
      ctx.fillText(f.name, 0, f.radius + 15);

      ctx.restore();
    }

    triggerParticles(x, y, color, count = 25) {
      for (let i = 0; i < count; i++) {
        const ang = Math.random() * Math.PI * 2;
        const spd = Math.random() * 5 + 2;
        this.particles.push({
          x: x,
          y: y,
          vx: Math.cos(ang) * spd,
          vy: Math.sin(ang) * spd,
          size: Math.random() * 3 + 2,
          color: color,
          alpha: 1.0
        });
      }
    }

    showActionText(text, x, y, color = "#fbbf24") {
      this.floatingText = {
        text: text,
        x: x,
        y: y,
        color: color,
        scale: 0.8,
        alpha: 1.0
      };
    }

    // Симуляция раунда 1х1 с аудио и комментатором
    async playRound(roundNum, data) {
      if (this.isSkipped) return;
      const delay = ms => new Promise(res => setTimeout(res, ms / this.speed));

      const winner = data.winner;
      const isKnockout = data.isKnockout;

      // Стартовый свисток на раунд
      if (roundNum === 1) {
        FutsalAudio.playWhistle("kickoff");
        FutsalAudio.commentate("kickoff");
      }

      // 1. Сближение бойцов в центре коробки
      this.f1.targetX = this.width * 0.44;
      this.f1.targetY = this.height * 0.5;
      this.f2.targetX = this.width * 0.56;
      this.f2.targetY = this.height * 0.5;
      this.ball.targetX = this.width * 0.5;
      this.ball.targetY = this.height * 0.5;

      await delay(700);

      // 2. Раскачка / финты
      FutsalAudio.playKick();
      this.f1.wobble = 2.0;
      this.f2.wobble = 2.0;
      await delay(600);

      if (roundNum === 1) {
        // Раунд 1: Панна
        if (winner === 1) {
          FutsalAudio.playKick();
          this.ball.targetX = this.f2.x + 40;
          this.ball.targetY = this.f2.y;
          this.triggerParticles(this.f2.x, this.f2.y, "#f59e0b", 30);
          this.showActionText(isKnockout ? "👑 PANNA KNOCKOUT!" : "⚡ ПРОБРОС В ДОМИК!", this.width / 2, this.height * 0.35, "#f59e0b");
          this.f2.isKnockedOut = true;
          this.f1.isWinner = true;
          FutsalAudio.playPannaFanfare();
          FutsalAudio.commentate("panna_knockout", this.f1.fullName, true);
        } else if (winner === 2) {
          FutsalAudio.playKick();
          this.ball.targetX = this.f1.x - 40;
          this.ball.targetY = this.f1.y;
          this.triggerParticles(this.f1.x, this.f1.y, "#06b6d4", 30);
          this.showActionText(isKnockout ? "👑 PANNA KNOCKOUT!" : "⚡ ПРОБРОС В ДОМИК!", this.width / 2, this.height * 0.35, "#06b6d4");
          this.f1.isKnockedOut = true;
          this.f2.isWinner = true;
          FutsalAudio.playPannaFanfare();
          FutsalAudio.commentate("panna_knockout", this.f2.fullName, true);
        } else {
          FutsalAudio.playPostHit();
          this.ball.targetX = this.width / 2;
          this.ball.targetY = this.height * 0.35;
          this.showActionText("🛡️ БЛОК НОГАМИ!", this.width / 2, this.height * 0.35, "#94a3b8");
          FutsalAudio.commentate("panna_draw");
        }
      } else if (roundNum === 2) {
        // Раунд 2: Удар по микро-воротам
        FutsalAudio.playKick();
        if (winner === 1) {
          this.ball.targetX = this.width - 24;
          this.ball.targetY = this.height / 2;
          this.triggerParticles(this.width - 24, this.height / 2, "#f59e0b", 25);
          this.showActionText("⚽ ГОЛ В МИКРО-ВОРОТА!", this.width / 2, this.height * 0.35, "#f59e0b");
          FutsalAudio.playGoalCheer();
          FutsalAudio.commentate("micro_goal", this.f1.fullName);
        } else if (winner === 2) {
          this.ball.targetX = 24;
          this.ball.targetY = this.height / 2;
          this.triggerParticles(24, this.height / 2, "#06b6d4", 25);
          this.showActionText("⚽ ГОЛ В МИКРО-ВОРОТА!", this.width / 2, this.height * 0.35, "#06b6d4");
          FutsalAudio.playGoalCheer();
          FutsalAudio.commentate("micro_goal", this.f2.fullName);
        } else {
          this.ball.targetX = this.width - 26;
          this.ball.targetY = this.height / 2 - 35;
          this.showActionText("⚡ ЗВОНКАЯ ШТАНГА!", this.width / 2, this.height * 0.35, "#e2e8f0");
          FutsalAudio.playPostHit();
        }
      } else {
        // Раунд 3: Борьба у борта
        this.f1.targetY = 60;
        this.f2.targetY = 70;
        this.ball.targetY = 55;
        FutsalAudio.playKick();
        await delay(500);

        if (winner === 1) {
          this.triggerParticles(this.f1.x, 60, "#f59e0b", 25);
          this.showActionText("💪 КОРПУС И ОТБОР!", this.width / 2, this.height * 0.35, "#f59e0b");
          this.f1.isWinner = true;
          FutsalAudio.commentate("cage_wall");
        } else if (winner === 2) {
          this.triggerParticles(this.f2.x, 60, "#06b6d4", 25);
          this.showActionText("💪 КОРПУС И ОТБОР!", this.width / 2, this.height * 0.35, "#06b6d4");
          this.f2.isWinner = true;
          FutsalAudio.commentate("cage_wall");
        } else {
          this.showActionText("🤝 БОЕВАЯ НИЧЬЯ У СЕТКИ!", this.width / 2, this.height * 0.35, "#94a3b8");
        }
      }

      await delay(1200);

      // Возврат на базовые позиции
      this.f1.targetX = this.width * 0.32;
      this.f1.targetY = this.height * 0.5;
      this.f2.targetX = this.width * 0.68;
      this.f2.targetY = this.height * 0.5;
      this.ball.targetX = this.width * 0.5;
      this.ball.targetY = this.height * 0.5;
      this.f1.isKnockedOut = false;
      this.f2.isKnockedOut = false;
    }
  }

  // ===========================================================================
  // 2. ОФИЦИАЛЬНЫЙ ФУТЗАЛЬНЫЙ ПАРКЕТ 5 НА 5
  // ===========================================================================

  class TeamMatchSimulation {
    constructor(canvas, team1, team2) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.team1 = team1;
      this.team2 = team2;

      this.speed = 1;
      this.isPaused = false;
      this.isSkipped = false;
      this.animId = null;

      this.width = 900;
      this.height = 460;
      this.lastWidth = 0;
      this.lastHeight = 0;
      this.resize();

      const roles1 = this.extractRoles(team1?.players, "T1");
      const roles2 = this.extractRoles(team2?.players, "T2");

      // 5 игроков команды 1 (Золотые, слева направо: GK x:70, FIX x:210, ALA x:330 y:110, ALA x:330 y:350, PIV x:410 y:230)
      this.t1Players = [
        { role: "GK", name: this.getShort(roles1.GK.name), x: 70, y: 230, base: { x: 70, y: 230 }, isGK: true, isFlying: false },
        { role: "FIX", name: this.getShort(roles1.FIX.name), x: 210, y: 230, base: { x: 210, y: 230 } },
        { role: "ALA", name: this.getShort(roles1.ALA1.name), x: 330, y: 110, base: { x: 330, y: 110 } },
        { role: "ALA", name: this.getShort(roles1.ALA2.name), x: 330, y: 350, base: { x: 330, y: 350 } },
        { role: "PIV", name: this.getShort(roles1.PIV.name), x: 410, y: 230, base: { x: 410, y: 230 } }
      ].map(p => ({
        ...p,
        targetX: p.x,
        targetY: p.y,
        radius: 18,
        color: "#f59e0b",
        glow: "rgba(245, 158, 11, 0.6)",
        team: 1,
        celebrating: false
      }));

      // 5 игроков команды 2 (Циановые, справа налево: GK x:830, FIX x:690, ALA x:570 y:110, ALA x:570 y:350, PIV x:490 y:230)
      this.t2Players = [
        { role: "GK", name: this.getShort(roles2.GK.name), x: 830, y: 230, base: { x: 830, y: 230 }, isGK: true, isFlying: false },
        { role: "FIX", name: this.getShort(roles2.FIX.name), x: 690, y: 230, base: { x: 690, y: 230 } },
        { role: "ALA", name: this.getShort(roles2.ALA1.name), x: 570, y: 110, base: { x: 570, y: 110 } },
        { role: "ALA", name: this.getShort(roles2.ALA2.name), x: 570, y: 350, base: { x: 570, y: 350 } },
        { role: "PIV", name: this.getShort(roles2.PIV.name), x: 490, y: 230, base: { x: 490, y: 230 } }
      ].map(p => ({
        ...p,
        targetX: p.x,
        targetY: p.y,
        radius: 18,
        color: "#06b6d4",
        glow: "rgba(6, 182, 212, 0.6)",
        team: 2,
        celebrating: false
      }));

      this.allPlayers = [...this.t1Players, ...this.t2Players];

      // Мяч
      this.ball = {
        x: 450,
        y: 230,
        targetX: 450,
        targetY: 230,
        radius: 6,
        trail: [],
        highSpeed: false
      };

      this.particles = [];
      this.floatingBanner = null;

      window.addEventListener("resize", () => this.resize());
      this.startLoop();
    }

    extractRoles(players, defaultPrefix = "Игрок") {
      const pool = Array.isArray(players) ? [...players] : [];
      const assigned = { GK: null, FIX: null, ALA1: null, ALA2: null, PIV: null };

      const isPos = (p, matches) => {
        if (!p) return false;
        const pos = (p.position || p.pos || "").toUpperCase();
        return matches.some(m => pos === m || pos.includes(m));
      };

      // 1. Точные совпадения по позиции
      let idx = pool.findIndex(p => isPos(p, ["GK", "ВРАТАРЬ", "ВР"]));
      if (idx !== -1) assigned.GK = pool.splice(idx, 1)[0];

      idx = pool.findIndex(p => isPos(p, ["PIV", "PIVOT", "FW", "СТОЛП", "ФОРВАРД"]));
      if (idx !== -1) assigned.PIV = pool.splice(idx, 1)[0];

      idx = pool.findIndex(p => isPos(p, ["FIX", "FIXO", "DF", "ЗАЩИТНИК"]));
      if (idx !== -1) assigned.FIX = pool.splice(idx, 1)[0];

      idx = pool.findIndex(p => isPos(p, ["ALA", "MF", "ВИНГЕР", "ПОЛУЗАЩИТНИК"]));
      if (idx !== -1) assigned.ALA1 = pool.splice(idx, 1)[0];

      idx = pool.findIndex(p => isPos(p, ["ALA", "MF", "ВИНГЕР", "ПОЛУЗАЩИТНИК"]));
      if (idx !== -1) assigned.ALA2 = pool.splice(idx, 1)[0];

      // 2. Оставшиеся роли заполняем оставшимися игроками
      const order = ["GK", "FIX", "ALA1", "ALA2", "PIV"];
      for (const r of order) {
        if (!assigned[r] && pool.length > 0) {
          assigned[r] = pool.shift();
        }
      }

      // 3. Fallbacks
      if (!assigned.GK) assigned.GK = { name: `${defaultPrefix} Вратарь`, position: "GK" };
      if (!assigned.FIX) assigned.FIX = { name: `${defaultPrefix} Защитник`, position: "FIX" };
      if (!assigned.ALA1) assigned.ALA1 = { name: `${defaultPrefix} Ала 1`, position: "ALA" };
      if (!assigned.ALA2) assigned.ALA2 = { name: `${defaultPrefix} Ала 2`, position: "ALA" };
      if (!assigned.PIV) assigned.PIV = { name: `${defaultPrefix} Столп`, position: "PIV" };

      return assigned;
    }

    getShort(name) {
      if (!name) return "Игрок";
      const parts = name.trim().split(/\s+/);
      return parts[0];
    }

    checkResize() {
      if (!this.canvas) return;
      const rect = this.canvas.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        if (Math.abs(rect.width - this.lastWidth) > 1 || Math.abs(rect.height - this.lastHeight) > 1) {
          this.resize();
        }
      }
    }

    resize() {
      if (!this.canvas) return;
      const rect = this.canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const w = rect.width > 0 ? rect.width : 900;
      const h = rect.height > 0 ? rect.height : 460;
      this.lastWidth = rect.width;
      this.lastHeight = rect.height;
      this.canvas.width = w * dpr;
      this.canvas.height = h * dpr;
      this.ctx.resetTransform();
      this.ctx.scale(dpr, dpr);
      this.scaleX = w / this.width;
      this.scaleY = h / this.height;
    }

    startLoop() {
      const loop = () => {
        this.update();
        this.draw();
        this.animId = requestAnimationFrame(loop);
      };
      this.animId = requestAnimationFrame(loop);
    }

    stop() {
      if (this.animId) cancelAnimationFrame(this.animId);
    }

    update() {
      this.checkResize();
      if (this.isPaused) return;

      const rate = 0.08 * this.speed;

      this.allPlayers.forEach(p => {
        p.x = lerp(p.x, p.targetX, rate);
        p.y = lerp(p.y, p.targetY, rate);
      });

      const ballRate = (this.ball.highSpeed ? 0.16 : 0.1) * this.speed;
      this.ball.x = lerp(this.ball.x, this.ball.targetX, ballRate);
      this.ball.y = lerp(this.ball.y, this.ball.targetY, ballRate);

      if (dist(this.ball.x, this.ball.y, this.ball.targetX, this.ball.targetY) > 8) {
        this.ball.trail.push({ x: this.ball.x, y: this.ball.y, alpha: 0.7 });
      }
      for (let i = this.ball.trail.length - 1; i >= 0; i--) {
        this.ball.trail[i].alpha -= 0.04 * this.speed;
        if (this.ball.trail[i].alpha <= 0) this.ball.trail.splice(i, 1);
      }

      for (let i = this.particles.length - 1; i >= 0; i--) {
        const p = this.particles[i];
        p.x += p.vx * this.speed;
        p.y += p.vy * this.speed;
        p.alpha -= 0.02 * this.speed;
        if (p.alpha <= 0) this.particles.splice(i, 1);
      }

      if (this.floatingBanner) {
        this.floatingBanner.timer -= 0.02 * this.speed;
        if (this.floatingBanner.timer <= 0) this.floatingBanner = null;
      }
    }

    draw() {
      const ctx = this.ctx;
      const w = this.width;
      const h = this.height;

      ctx.save();
      ctx.scale(this.scaleX, this.scaleY);

      // Изумрудно-синий паркет
      const grad = ctx.createLinearGradient(0, 0, 0, h);
      grad.addColorStop(0, "#064e3b");
      grad.addColorStop(0.5, "#047857");
      grad.addColorStop(1, "#064e3b");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, w, h);

      // Текстура досок паркета
      ctx.strokeStyle = "rgba(255, 255, 255, 0.035)";
      ctx.lineWidth = 1;
      for (let x = 0; x < w; x += 30) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, h);
        ctx.stroke();
      }

      // Разметка
      ctx.save();
      ctx.strokeStyle = "rgba(255, 255, 255, 0.75)";
      ctx.lineWidth = 2.5;

      ctx.strokeRect(30, 20, w - 60, h - 40);

      ctx.beginPath();
      ctx.moveTo(w / 2, 20);
      ctx.lineTo(w / 2, h - 20);
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(w / 2, h / 2, 60, 0, Math.PI * 2);
      ctx.stroke();

      ctx.fillStyle = "#ffffff";
      ctx.beginPath();
      ctx.arc(w / 2, h / 2, 4, 0, Math.PI * 2);
      ctx.fill();

      // 6-метровые вратарские зоны
      ctx.beginPath();
      ctx.arc(30, h / 2, 95, -Math.PI / 2, Math.PI / 2);
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(w - 30, h / 2, 95, Math.PI / 2, -Math.PI / 2);
      ctx.stroke();

      // 6м пенальти
      ctx.beginPath();
      ctx.arc(125, h / 2, 3, 0, Math.PI * 2);
      ctx.fill();

      ctx.beginPath();
      ctx.arc(w - 125, h / 2, 3, 0, Math.PI * 2);
      ctx.fill();

      // 10м дабл-пенальти
      ctx.fillStyle = "#fbbf24";
      ctx.fillRect(190, h / 2 - 4, 3, 8);
      ctx.fillRect(w - 193, h / 2 - 4, 3, 8);
      ctx.restore();

      // Ворота
      ctx.fillStyle = "rgba(255, 255, 255, 0.2)";
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 3;
      ctx.strokeRect(10, h / 2 - 45, 20, 90);
      ctx.fillRect(10, h / 2 - 45, 20, 90);

      ctx.strokeRect(w - 30, h / 2 - 45, 20, 90);
      ctx.fillRect(w - 30, h / 2 - 45, 20, 90);

      // След мяча
      this.ball.trail.forEach(t => {
        ctx.fillStyle = `rgba(255, 255, 255, ${t.alpha * 0.4})`;
        ctx.beginPath();
        ctx.arc(t.x, t.y, this.ball.radius, 0, Math.PI * 2);
        ctx.fill();
      });

      // Мяч
      ctx.save();
      ctx.fillStyle = "rgba(0, 0, 0, 0.5)";
      ctx.beginPath();
      ctx.ellipse(this.ball.x, this.ball.y + 5, this.ball.radius * 1.1, this.ball.radius * 0.6, 0, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#ffffff";
      ctx.shadowColor = "#ffffff";
      ctx.shadowBlur = this.ball.highSpeed ? 14 : 6;
      ctx.beginPath();
      ctx.arc(this.ball.x, this.ball.y, this.ball.radius, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "#020617";
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.restore();

      // Игроки
      this.allPlayers.forEach(p => this.drawPlayer(p));

      // Частицы
      this.particles.forEach(p => {
        ctx.fillStyle = p.color;
        ctx.globalAlpha = p.alpha;
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.size, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1.0;
      });

      // Баннер
      if (this.floatingBanner) {
        ctx.save();
        ctx.fillStyle = "rgba(2, 6, 23, 0.9)";
        ctx.strokeStyle = this.floatingBanner.color;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.roundRect(w / 2 - 170, 45, 340, 50, 15);
        ctx.fill();
        ctx.stroke();

        ctx.fillStyle = this.floatingBanner.color;
        ctx.font = "900 15px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(this.floatingBanner.title, w / 2, 68);

        ctx.fillStyle = "#ffffff";
        ctx.font = "bold 11px sans-serif";
        ctx.fillText(this.floatingBanner.sub, w / 2, 85);
        ctx.restore();
      }

      ctx.restore();
    }

    drawPlayer(p) {
      const ctx = this.ctx;
      ctx.save();
      ctx.translate(p.x, p.y);

      ctx.fillStyle = "rgba(0, 0, 0, 0.6)";
      ctx.beginPath();
      ctx.ellipse(0, p.radius + 2, p.radius * 0.85, 6, 0, 0, Math.PI * 2);
      ctx.fill();

      ctx.shadowColor = p.isFlying ? "#f43f5e" : p.glow;
      ctx.shadowBlur = 14;

      ctx.fillStyle = p.isFlying ? "#f43f5e" : p.color;
      ctx.beginPath();
      ctx.arc(0, 0, p.radius, 0, Math.PI * 2);
      ctx.fill();

      ctx.shadowBlur = 0;
      ctx.fillStyle = p.isGK && !p.isFlying ? "#1e293b" : "#0f172a";
      ctx.beginPath();
      ctx.arc(0, 0, p.radius - 2.5, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = p.isFlying ? "#f43f5e" : p.color;
      ctx.font = "900 9px sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(p.isFlying ? "5th" : p.role, 0, 0);

      ctx.font = "bold 8px sans-serif";
      const nameWidth = Math.max(54, Math.round(ctx.measureText(p.name).width + 12));
      ctx.fillStyle = "rgba(15, 23, 42, 0.9)";
      ctx.strokeStyle = p.color;
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      ctx.roundRect(-nameWidth / 2, p.radius + 4, nameWidth, 14, 4);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = "#ffffff";
      ctx.textAlign = "center";
      ctx.fillText(p.name, 0, p.radius + 11.5);

      if (p.celebrating) {
        ctx.font = "14px sans-serif";
        ctx.fillText("🎉", 0, -p.radius - 8);
      }

      ctx.restore();
    }

    triggerConfetti(x, y, color) {
      for (let i = 0; i < 40; i++) {
        const ang = Math.random() * Math.PI * 2;
        const spd = Math.random() * 6 + 2;
        this.particles.push({
          x: x,
          y: y,
          vx: Math.cos(ang) * spd,
          vy: Math.sin(ang) * spd,
          size: Math.random() * 3 + 2,
          color: i % 2 === 0 ? color : "#ffffff",
          alpha: 1.0
        });
      }
    }

    showBanner(title, sub, color = "#10b981") {
      this.floatingBanner = { title, sub, color, timer: 1.8 };
    }

    resetFormations() {
      this.allPlayers.forEach(p => {
        p.targetX = p.base.x;
        p.targetY = p.base.y;
        p.celebrating = false;
      });
      this.ball.targetX = 450;
      this.ball.targetY = 230;
      this.ball.highSpeed = false;
    }

    // Симуляция игрового момента 5х5 с аудио и комментатором
    async playEvent(ev) {
      if (this.isSkipped) return;
      const delay = ms => new Promise(res => setTimeout(res, ms / this.speed));

      const type = ev.type;
      const team = ev.team;

      if (type === "attack") {
        const attTeam = team === 1 ? this.t1Players : this.t2Players;
        const defGK = team === 1 ? this.t2Players[0] : this.t1Players[0];
        const targetGoalX = team === 1 ? 870 : 30;

        // Распасовка
        FutsalAudio.playKick();
        this.ball.targetX = attTeam[2].x;
        this.ball.targetY = attTeam[2].y;
        await delay(450);

        FutsalAudio.playKick();
        this.ball.targetX = attTeam[4].x;
        this.ball.targetY = attTeam[4].y;
        await delay(450);

        // Удар
        FutsalAudio.playKick();
        this.ball.highSpeed = true;
        this.ball.targetX = targetGoalX;
        this.ball.targetY = 200 + Math.random() * 60;
        defGK.targetY = this.ball.targetY;
        await delay(500);

        // Сейв вратаря
        FutsalAudio.playSave();
        FutsalAudio.commentate("save");
        this.triggerConfetti(defGK.x, defGK.y, "#38bdf8");
        this.ball.targetX = targetGoalX + (team === 1 ? -40 : 40);
        this.ball.targetY = this.ball.targetY + (Math.random() > 0.5 ? 50 : -50);
        this.showBanner("🧤 СЕЙВ ВРАТАРЯ!", "Перевод на угловой", "#38bdf8");
        await delay(800);

      } else if (type === "goal" || type === "clutch_goal") {
        const attTeam = team === 1 ? this.t1Players : this.t2Players;
        const targetGoalX = team === 1 ? 885 : 15;
        const scorer = attTeam[4];

        // Голевой пас на Пивота
        FutsalAudio.playKick();
        this.ball.targetX = scorer.x;
        this.ball.targetY = scorer.y;
        await delay(450);

        // Удар в сетку ворот!
        FutsalAudio.playKick();
        this.ball.highSpeed = true;
        this.ball.targetX = targetGoalX;
        this.ball.targetY = 215 + Math.random() * 30;
        await delay(400);

        // Гол!
        FutsalAudio.playGoalCheer();
        FutsalAudio.commentate("goal", ev.scorer || scorer.name, true);
        this.triggerConfetti(targetGoalX, this.ball.targetY, team === 1 ? "#f59e0b" : "#06b6d4");
        scorer.celebrating = true;
        this.showBanner(`⚽ ГО-О-ОЛ! ${team === 1 ? '1' : '2'}!`, ev.scorer || scorer.name, team === 1 ? "#f59e0b" : "#06b6d4");
        await delay(1300);

        // Возврат на центр
        this.resetFormations();
        await delay(600);

      } else if (type === "foul") {
        FutsalAudio.playWhistle("foul");
        FutsalAudio.commentate("foul");

        this.t1Players[1].targetX = 430;
        this.t2Players[4].targetX = 460;
        this.ball.targetX = 445;
        await delay(500);

        this.triggerConfetti(445, 230, "#eab308");
        this.showBanner("🟨 ФОЛ НА ПАРКЕТЕ!", ev.text || "Срыв атаки", "#eab308");
        await delay(900);
        this.resetFormations();

      } else if (type === "double_penalty") {
        FutsalAudio.playWhistle("foul");
        FutsalAudio.commentate("double_penalty", ev.scorer);

        const shooter = team === 1 ? this.t1Players[4] : this.t2Players[4];
        const gk = team === 1 ? this.t2Players[0] : this.t1Players[0];
        const spotX = team === 1 ? 707 : 193;
        const goalX = team === 1 ? 885 : 15;

        this.allPlayers.forEach(p => {
          p.targetY = p.y < 230 ? 60 : 400;
        });

        shooter.targetX = spotX - (team === 1 ? 25 : -25);
        shooter.targetY = 230;
        this.ball.targetX = spotX;
        this.ball.targetY = 230;
        gk.targetX = team === 1 ? 850 : 50;
        gk.targetY = 230;

        this.showBanner("🎯 10-МЕТРОВЫЙ ДАБЛ-ПЕНАЛЬТИ!", "Дуэль с вратарем без стенки!", "#fbbf24");
        await delay(1200);

        FutsalAudio.playKick();
        this.ball.highSpeed = true;
        this.ball.targetX = goalX;
        this.ball.targetY = 230;
        await delay(450);

        FutsalAudio.playGoalCheer();
        this.triggerConfetti(goalX, 230, "#10b981");
        await delay(900);
        this.resetFormations();

      } else if (type === "flying_gk" || type === "fifth_field") {
        FutsalAudio.commentate("flying_gk");
        const flyingGK = team === 1 ? this.t1Players[0] : this.t2Players[0];
        flyingGK.isFlying = true;
        flyingGK.targetX = team === 1 ? 620 : 280;
        flyingGK.targetY = 160;

        this.showBanner("👕 ВРАТАРЬ-ГОНЯЛА!", "Подключение 5-го полевого в манишке", "#f43f5e");
        await delay(1200);

      } else if (type === "save") {
        const defGK = team === 1 ? this.t2Players[0] : this.t1Players[0];
        FutsalAudio.playSave();
        FutsalAudio.commentate("save");
        this.triggerConfetti(defGK.x, defGK.y, "#38bdf8");
        this.showBanner("🧤 СЕЙВ ТАЙМА!", "Шпагат на ленточке ворот", "#38bdf8");
        await delay(900);

      } else if (type === "halftime") {
        FutsalAudio.playWhistle("halftime");
        FutsalAudio.commentate("halftime");
        this.showBanner("⏱️ ПЕРЕРЫВ!", "25 минут позади", "#94a3b8");
        this.resetFormations();
        await delay(900);

      } else if (type === "fulltime") {
        FutsalAudio.playWhistle("fulltime");
        FutsalAudio.playGoalCheer();
        FutsalAudio.commentate("fulltime", "", true);
        this.showBanner("🏆 ФИНАЛЬНЫЙ СВИСТОК!", "Матч окончен!", "#10b981");
        await delay(1000);
      }
    }
  }

  // ===========================================================================
  // PUBLIC API: Futsal2D
  // ===========================================================================

  window.Futsal2D = {
    // 1x1
    initSoloPanna(canvasId, p1, p2) {
      const canvas = document.getElementById(canvasId);
      if (!canvas) return;
      if (Futsal2D.solo) Futsal2D.solo.stop();
      Futsal2D.solo = new PannaCageSimulation(canvas, p1, p2);
      return Futsal2D.solo;
    },

    playPannaRound(roundNum, data) {
      if (!Futsal2D.solo) return Promise.resolve();
      return Futsal2D.solo.playRound(roundNum, data);
    },

    // 5x5
    initTeamMatch(canvasId, team1, team2) {
      const canvas = document.getElementById(canvasId);
      if (!canvas) return;
      if (Futsal2D.team) Futsal2D.team.stop();
      Futsal2D.team = new TeamMatchSimulation(canvas, team1, team2);
      return Futsal2D.team;
    },

    playTeamEvent(ev) {
      if (!Futsal2D.team) return Promise.resolve();
      return Futsal2D.team.playEvent(ev);
    },

    // Controls
    togglePause(mode) {
      const sim = mode === "solo" ? Futsal2D.solo : Futsal2D.team;
      if (!sim) return false;
      sim.isPaused = !sim.isPaused;
      return sim.isPaused;
    },

    setSpeed(mode, speed) {
      const sim = mode === "solo" ? Futsal2D.solo : Futsal2D.team;
      if (sim) sim.speed = speed;
    },

    skipToEnd(mode) {
      const sim = mode === "solo" ? Futsal2D.solo : Futsal2D.team;
      if (sim) {
        sim.isSkipped = true;
        sim.speed = 10;
      }
    },

    toggleSound() {
      const muted = FutsalAudio.toggleMute();
      const soloBtn = document.getElementById("solo-sound-btn");
      const teamBtn = document.getElementById("team-sound-btn");
      const soloTxt = document.getElementById("solo-sound-text");
      const teamTxt = document.getElementById("team-sound-text");

      const iconClass = muted ? "fa-volume-xmark text-slate-500" : "fa-volume-high text-amber-400";
      const iconTeamClass = muted ? "fa-volume-xmark text-slate-500" : "fa-volume-high text-emerald-400";
      const txt = muted ? "Звук: ВЫКЛ" : "Звук: ВКЛ";

      if (soloBtn && soloTxt) {
        soloBtn.querySelector("i").className = `fa-solid ${iconClass}`;
        soloTxt.innerText = txt;
        soloBtn.classList.toggle("opacity-60", muted);
      }
      if (teamBtn && teamTxt) {
        teamBtn.querySelector("i").className = `fa-solid ${iconTeamClass}`;
        teamTxt.innerText = txt;
        teamBtn.classList.toggle("opacity-60", muted);
      }
      return !muted;
    }
  };

  // Global helper
  window.toggleDuelSound = () => window.Futsal2D.toggleSound();

})();
