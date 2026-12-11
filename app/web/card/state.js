export const cardId = Number(window.location.pathname.split("/").pop());

export const state = {
  card: null,
};

const toast = document.getElementById("toast");
let toastTimer = null;

export function showToast(message, isError = false) {
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 2600);
}
