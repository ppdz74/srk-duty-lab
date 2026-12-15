-- Учебная БД lab: клиенты и страховые полисы (синтетические данные).
CREATE TABLE clients (
  id         integer PRIMARY KEY,
  full_name  text NOT NULL,
  city       text,
  birth_date date,
  phone      text
);

CREATE TABLE policies (
  id         integer PRIMARY KEY,
  client_id  integer NOT NULL REFERENCES clients(id),
  product    text NOT NULL,
  premium    numeric(12,2),
  start_date date,
  end_date   date,
  status     text CHECK (status IN ('active', 'expired', 'cancelled'))
);
