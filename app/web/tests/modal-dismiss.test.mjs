import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const source = readFileSync(new URL("../common.js", import.meta.url), "utf8");

function setup() {
  const dom = new JSDOM(
    '<div id="backdrop" hidden><div id="panel"><p id="front">选中这段正面</p></div></div>',
    { runScripts: "outside-only" },
  );
  dom.window.eval(source);
  const backdrop = dom.window.document.getElementById("backdrop");
  const closes = { count: 0 };
  dom.window.cm.bindModalDismiss(backdrop, () => {
    closes.count += 1;
    backdrop.hidden = true;
  });
  backdrop.hidden = false;
  return { dom, backdrop, closes };
}

function fire(dom, target, type) {
  target.dispatchEvent(new dom.window.Event(type, { bubbles: true }));
}

test("在弹窗内起拖、到蒙层松手不关闭弹窗", () => {
  const { dom, backdrop, closes } = setup();
  const front = dom.window.document.getElementById("front");

  fire(dom, front, "pointerdown");
  fire(dom, backdrop, "pointerup");
  fire(dom, backdrop, "click");

  assert.equal(closes.count, 0);
  assert.equal(backdrop.hidden, false);
});

test("按下与松开都在蒙层上时点击关闭弹窗", () => {
  const { dom, backdrop, closes } = setup();

  fire(dom, backdrop, "pointerdown");
  fire(dom, backdrop, "pointerup");
  fire(dom, backdrop, "click");

  assert.equal(closes.count, 1);
  assert.equal(backdrop.hidden, true);
});

test("Esc 关闭弹窗，关闭后再按 Esc 不重复触发", () => {
  const { dom, backdrop, closes } = setup();
  const press = () =>
    dom.window.document.dispatchEvent(
      new dom.window.KeyboardEvent("keydown", {
        key: "Escape",
        bubbles: true,
      }),
    );

  press();
  assert.equal(closes.count, 1);
  assert.equal(backdrop.hidden, true);

  press();
  assert.equal(closes.count, 1);
});
