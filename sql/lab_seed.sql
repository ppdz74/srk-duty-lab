-- Учебные данные для БД lab: 10 клиентов, 15 полисов.
BEGIN;

INSERT INTO clients (id, full_name, city, birth_date, phone) VALUES
  (1,  'Ivanov Ivan',      'Yekaterinburg', '1990-03-12', '+79120000001'),
  (2,  'Petrova Anna',     'Yekaterinburg', '1985-07-01', NULL),
  (3,  'Sidorov Oleg',     'Moscow',        '1978-11-23', '+79160000003'),
  (4,  'Kuznetsova Olga',  'Perm',          '1995-02-14', '+79020000004'),
  (5,  'Smirnov Pavel',    'Yekaterinburg', '2000-09-30', NULL),
  (6,  'Volkova Irina',    'Moscow',        '1969-05-05', '+79260000006'),
  (7,  'Morozov Dmitry',   'Chelyabinsk',   '1982-12-01', '+79080000007'),
  (8,  'Lebedeva Maria',   'Perm',          '1998-04-18', '+79020000008'),
  (9,  'Kozlov Artem',     'Yekaterinburg', '1993-08-08', '+79120000009'),
  (10, 'Novikova Elena',   'Tyumen',        '1975-01-20', NULL);

INSERT INTO policies (id, client_id, product, premium, start_date, end_date, status) VALUES
  (1,  1, 'OSAGO',      8500.00, '2026-01-15', '2027-01-14', 'active'),
  (2,  1, 'KASKO',     64000.00, '2026-10-03', '2027-10-02', 'active'),
  (3,  2, 'LIFE',      30000.00, '2026-10-10', '2031-10-09', 'active'),
  (4,  3, 'ISZH',     500000.00, '2025-06-01', '2030-05-31', 'active'),
  (5,  3, 'OSAGO',      9200.00, '2025-03-01', '2026-02-28', 'expired'),
  (6,  4, 'PROPERTY',   4500.00, '2026-10-20', '2027-10-19', 'active'),
  (7,  4, 'OSAGO',      7800.00, '2026-10-25', '2027-10-24', 'active'),
  (8,  5, 'OSAGO',     12000.00, '2026-09-05', '2027-09-04', 'cancelled'),
  (9,  6, 'ISZH',    1000000.00, '2026-10-01', '2031-09-30', 'active'),
  (10, 6, 'LIFE',      45000.00, '2024-05-10', '2029-05-09', 'active'),
  (11, 7, 'KASKO',     71000.00, '2025-11-01', '2026-10-31', 'expired'),
  (12, 7, 'OSAGO',      9900.00, '2026-11-02', '2027-11-01', 'active'),
  (13, 8, 'PROPERTY',   3900.00, '2026-10-15', '2027-10-14', 'cancelled'),
  (14, 8, 'LIFE',      28000.00, '2026-10-28', '2031-10-27', 'active'),
  (15, 2, 'PROPERTY',      NULL, '2026-11-05', '2027-11-04', 'active');

COMMIT;
