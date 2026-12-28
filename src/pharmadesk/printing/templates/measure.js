/*
 * Receipt measurement.
 *
 * The script only reports geometry.  It waits until web fonts and images have
 * settled, then measures the `#receipt` element itself.  JavaScript never
 * calculates any figure: all values arrive pre-formatted in the HTML by
 * Python.
 *
 * Qt's `runJavaScript` does not await Promises, so readiness is published on
 * `window.__pharmadeskMeasureState` and Python polls it.  The final result is a
 * JSON string, which keeps one stable contract across Qt versions.
 */
(function () {
  "use strict";

  window.__pharmadeskMeasureState = "waiting";
  window.__pharmadeskMeasureError = "";

  function fail(message) {
    window.__pharmadeskMeasureError = String(message || "unknown_error");
    window.__pharmadeskMeasureState = "error";
  }

  function waitForImages() {
    var images = Array.prototype.slice.call(document.images || []);
    if (!images.length) {
      return Promise.resolve();
    }
    return Promise.all(
      images.map(function (image) {
        if (image.complete) {
          return Promise.resolve();
        }
        return new Promise(function (resolve) {
          image.addEventListener("load", resolve, { once: true });
          image.addEventListener("error", resolve, { once: true });
        });
      })
    );
  }

  function settle() {
    return new Promise(function (resolve) {
      setTimeout(resolve, 16);
    });
  }

  function horizontalOverflow(element, rect) {
    var nodes = element.querySelectorAll("*");
    var overflow = Math.max(0, element.scrollWidth - element.clientWidth);
    for (var index = 0; index < nodes.length; index += 1) {
      var nodeRect = nodes[index].getBoundingClientRect();
      overflow = Math.max(
        overflow,
        rect.left - nodeRect.left,
        nodeRect.right - rect.right
      );
    }
    return overflow;
  }

  window.__pharmadeskMeasureReceipt = function () {
    try {
      var element = document.getElementById("receipt");
      if (!element) {
        return JSON.stringify({ ok: false, error: "missing_receipt_element" });
      }
      var rect = element.getBoundingClientRect();
      if (!rect.width || !rect.height) {
        return JSON.stringify({ ok: false, error: "zero_size_receipt_element" });
      }
      return JSON.stringify({
        ok: true,
        width_px: rect.width,
        height_px: element.scrollHeight,
        scroll_width_px: element.scrollWidth,
        scroll_height_px: element.scrollHeight,
        client_width_px: element.clientWidth,
        client_height_px: element.clientHeight,
        overflow_px: horizontalOverflow(element, rect),
        fonts_ready: document.fonts ? document.fonts.status === "loaded" : true,
        images_ready: true
      });
    } catch (error) {
      return JSON.stringify({
        ok: false,
        error: error && error.message ? error.message : String(error)
      });
    }
  };

  try {
    var fontsReady = document.fonts ? document.fonts.ready : Promise.resolve();
    Promise.resolve(fontsReady)
      .then(waitForImages)
      .then(settle)
      .then(function () {
        window.__pharmadeskMeasureState = "ready";
      })
      .catch(function (error) {
        fail(error && error.message ? error.message : error);
      });
  } catch (error) {
    fail(error && error.message ? error.message : error);
  }

  return "initialized";
})();
