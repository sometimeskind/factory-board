// Floor's replay: the runs of the last hours on the page's own machines. It loads nothing: the
// runs are the list in #replay, which the server wrote and escaped. Text from there is set as
// text, never as HTML. The page's policy refuses a style attribute, so how things look is in
// board.css, by class.
"use strict";

(() => {
  const panel = document.getElementById("replay");
  if (!panel) return; // No run in the last hours.

  const STEP = 60; // Seconds of the past for each move,
  const PACE = 100; // and the milliseconds a move takes: six hours play in 36 seconds.

  const main = document.querySelector("main");
  const button = panel.querySelector("button");
  const slider = panel.querySelector("input");
  const clock = panel.querySelector("output");
  const since = Number(panel.dataset.since);
  const until = Number(panel.dataset.until);
  const still = matchMedia("(prefers-reduced-motion: reduce)");

  // In the order they started.
  const runs = Array.from(panel.querySelectorAll("li"), (entry) => ({
    ...entry.dataset,
    start: Number(entry.dataset.start),
    end: Number(entry.dataset.end),
  }));

  const stations = new Map();
  for (const element of document.querySelectorAll(".station")) {
    const caption = document.createElement("p");
    caption.className = "then";
    element.append(caption);
    stations.set(element.id.replace("stage-", ""), {
      element,
      caption,
      machine: element.querySelector(".machine"),
      belt: element.querySelector(".belt"),
      // Whether the stage has a run now.
      on: element.classList.contains("on"),
    });
  }

  function crateOf(run) {
    const element = document.createElement("span");
    element.className = "crate past";
    if (run.letter) {
      const letter = document.createElement("b");
      letter.textContent = run.letter;
      element.classList.add(`c${run.colour}`);
      element.append(letter, " ");
    }
    element.append(run.label);
    return element;
  }

  // One crate for all the runs on one issue.
  const crates = new Map();
  for (const run of runs) {
    if (!crates.has(run.crate)) crates.set(run.crate, { element: crateOf(run), runs: [] });
    crates.get(run.crate).runs.push(run);
  }

  const going = (list, at) => list.filter((run) => run.start <= at && at < run.end);

  // Where a crate is: in the machine of its run, on the belt of its next run's stage between two
  // runs, and nowhere before its first and after its last.
  function placeOf(crate, at) {
    const run = going(crate.runs, at).pop();
    if (run) return stations.get(run.stage)?.machine;
    if (crate.runs[0].start > at) return undefined;
    const next = crate.runs.find((later) => later.start > at);
    return next && stations.get(next.stage)?.belt;
  }

  function move(crate, place) {
    const { element } = crate;
    if (!place) {
      element.remove();
      return;
    }
    if (element.parentElement === place) return;
    const from = element.isConnected ? element.getBoundingClientRect() : null;
    for (const animation of element.getAnimations()) animation.cancel();
    place.append(element);
    if (still.matches) return;
    if (from) {
      const to = element.getBoundingClientRect();
      const shift = `translate(${from.x - to.x}px, ${from.y - to.y}px)`;
      element.animate([{ transform: shift }, { transform: "none" }], {
        duration: 400,
        easing: "ease-in-out",
      });
    } else {
      element.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 250 });
    }
  }

  const captionOf = (run, at) =>
    `${Math.floor((at - run.start) / 60)} of ${run.cap} min${run.title ? `: ${run.title}` : ""}`;

  // The floor as it was `at` this time. At the end it is the page as the server sent it.
  function draw(at) {
    const now = at >= until;
    main.classList.toggle("replaying", !now);
    for (const [stage, station] of stations) {
      const here = now ? [] : going(runs, at).filter((run) => run.stage === stage);
      station.element.classList.toggle("on", now ? station.on : here.length > 0);
      station.caption.textContent = here.map((run) => captionOf(run, at)).join("; ") || "idle";
    }
    for (const crate of crates.values()) {
      const urgent = going(crate.runs, at).some((run) => run.urgent === "yes");
      crate.element.classList.toggle("hot", urgent);
      move(crate, now ? undefined : placeOf(crate, at));
    }
    const time = now ? "Now" : `${new Date(at * 1000).toISOString().slice(11, 16)} UTC`;
    clock.textContent = time;
    slider.value = String(at);
    slider.setAttribute("aria-valuetext", time);
  }

  const label = button.textContent;
  let timer = 0;

  function stop() {
    clearInterval(timer);
    timer = 0;
    button.textContent = label;
  }

  button.addEventListener("click", () => {
    if (timer) {
      stop();
      return;
    }
    button.textContent = "Pause";
    if (Number(slider.value) >= until) draw(since);
    timer = setInterval(() => {
      const at = Math.min(until, Number(slider.value) + STEP);
      draw(at);
      if (at >= until) stop();
    }, PACE);
  });

  slider.addEventListener("input", () => {
    stop();
    draw(Number(slider.value));
  });

  draw(until);
  panel.hidden = false;
})();
