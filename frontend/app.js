const form = document.querySelector("#application");
const score = document.querySelector("#score");
const result = document.querySelector("#result");
const details = document.querySelector("#details");
const historyGrid = document.querySelector(".history");
const months = [
  [2, 3913, 0],
  [2, 3102, 689],
  [1, 689, 0],
  [0, 0, 0],
  [0, 0, 0],
  [0, 0, 0],
];

months.forEach(([status, bill, paid], index) => {
  const month = index + 1;
  const code = month === 1 ? 0 : month;
  historyGrid.insertAdjacentHTML(
    "beforeend",
    `
    <span>${month}</span>
    <input required type="number" name="PAY_${code}" aria-label="Статус ${month}" min="-2" max="8" value="${status}">
    <input required type="number" name="BILL_AMT${month}" aria-label="Счёт ${month}" value="${bill}">
    <input required type="number" name="PAY_AMT${month}" aria-label="Платёж ${month}" min="0" value="${paid}">
  `,
  );
});

async function request(path, options) {
  const response = await fetch("/api/" + path, options);
  if (!response.ok)
    throw Error(
      response.status === 422
        ? "Проверьте поля заявки."
        : "Сервис временно недоступен.",
    );
  return response;
}

const headers = { "Content-Type": "application/json" };
const modelInfo = request("model/info")
  .then((r) => r.json())
  .then((info) => {
    if (info.experiment_enabled) {
      let subject = localStorage.getItem("scoring-subject");
      if (!subject) {
        subject = crypto.getRandomValues(new Uint32Array(4)).join("-");
        localStorage.setItem("scoring-subject", subject);
      }
      headers["X-Subject-ID"] = subject;
    }
    document.querySelector("#model").textContent =
      "Модель " + info.model_version + " · " + info.engine;
  })
  .catch(() => {
    document.querySelector("#model").textContent = "Нет связи с моделью";
  });

let revision = 0;
function clearScore() {
  revision++;
  score.textContent = "—";
  result.textContent = "Запустите расчёт для текущей заявки.";
  details.textContent = "";
}
form.addEventListener("reset", clearScore);
form.addEventListener("input", clearScore);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  clearScore();
  const current = revision;
  result.textContent = "Расчёт…";
  const values = Object.fromEntries(
    [...new FormData(form)].map(([key, value]) => [key, Number(value)]),
  );
  try {
    await modelInfo;
    const response = await request("predict", {
      method: "POST",
      headers,
      body: JSON.stringify(values),
    });
    const data = await response.json();
    if (revision !== current) return;
    score.textContent =
      (data.probability * 100).toLocaleString("ru-RU", {
        maximumFractionDigits: 2,
      }) + " %";
    result.textContent = data.prediction
      ? "Класс 1 · прогнозируется дефолт"
      : "Класс 0 · дефолт не прогнозируется";
    details.textContent =
      data.model_version +
      " · " +
      response.headers.get("X-Duration-Ms") +
      " мс";
  } catch (error) {
    if (revision === current) result.textContent = error.message;
  }
});
