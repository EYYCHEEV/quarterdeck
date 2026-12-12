const post = async (url, name, body) => {
  const response = await fetch(new URL(`/standin/${name}`, url), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`the stand-in answered ${response.status} to ${name}`);
};

export const prepare = ({ url }) => post(url, "reset", {});

export const incoming = ({ url, seat, message }) => post(url, "say", { seat, text: message });

export const offline = async ({ url }) => {
  await post(url, "machine", { label: "devbox-s1", machineState: "offline" });
  return () => post(url, "machine", { label: "devbox-s1", machineState: "connected" });
};
