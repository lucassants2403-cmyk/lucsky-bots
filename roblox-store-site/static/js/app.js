const observer = new IntersectionObserver((entries) => {
  entries.forEach((entry) => {
    if (entry.isIntersecting) {
      entry.target.classList.add("visible");
    }
  });
}, { threshold: 0.15 });

document.querySelectorAll(".reveal-on-scroll").forEach((element) => {
  observer.observe(element);
});

const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content");
if (csrfToken) {
  document.querySelectorAll('form[method="post"], form[method="POST"]').forEach((form) => {
    if (form.querySelector('input[name="csrf_token"]')) {
      return;
    }
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = "csrf_token";
    input.value = csrfToken;
    form.appendChild(input);
  });
}

document.querySelectorAll("[data-filter-input]").forEach((input) => {
  const targetSelector = input.getAttribute("data-filter-target");
  if (!targetSelector) {
    return;
  }

  const emptySelector = input.getAttribute("data-filter-empty");
  const emptyState = emptySelector ? document.querySelector(emptySelector) : null;

  const applyFilter = () => {
    const term = (input.value || "").trim().toLowerCase();
    const targets = Array.from(document.querySelectorAll(targetSelector));
    let visibleCount = 0;

    targets.forEach((target) => {
      const haystack = (target.getAttribute("data-filter-text") || target.textContent || "").toLowerCase();
      const matches = !term || haystack.includes(term);
      target.hidden = !matches;
      if (matches) {
        visibleCount += 1;
      }
    });

    if (emptyState) {
      emptyState.hidden = visibleCount !== 0;
    }
  };

  input.addEventListener("input", applyFilter);
  applyFilter();
});
