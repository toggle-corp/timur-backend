"use strict";

(() => {
  // Crockford base32, the ULID alphabet
  const ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

  function generateUlid() {
    let time = Date.now();
    let timePart = "";
    for (let i = 0; i < 10; i += 1) {
      timePart = ALPHABET[time % 32] + timePart;
      time = Math.floor(time / 32);
    }
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const randomPart = Array.from(bytes, (byte) => ALPHABET[byte % 32]).join("");
    return timePart + randomPart;
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-generate-ulid-for]");
    if (!button) {
      return;
    }
    event.preventDefault();
    document.getElementById(button.dataset.generateUlidFor).value = generateUlid();
  });
})();
