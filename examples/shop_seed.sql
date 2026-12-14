-- Synthetic rows for the shop fixture. IDs are explicit so the seed is repeatable.
INSERT INTO customers (customer_id, name, email, city, created_at) VALUES
    (1, 'Aarav Mehta', 'aarav.mehta@example.com', 'Bengaluru', '2025-01-14'),
    (2, 'Diya Sharma', 'diya.sharma@example.com', 'Mysuru',    '2025-02-03'),
    (3, 'Kabir Nair',  'kabir.nair@example.com',  'Kochi',     '2025-02-20'),
    (4, 'Meera Iyer',  'meera.iyer@example.com',  'Chennai',   '2025-03-11'),
    (5, 'Rohan Verma', 'rohan.verma@example.com', 'Pune',      '2025-03-29');

INSERT INTO orders (order_id, customer_id, order_date, status, total_amount) VALUES
    (101, 1, '2025-04-02', 'delivered', 2499.00),
    (102, 1, '2025-04-19', 'delivered',  899.50),
    (103, 2, '2025-04-21', 'shipped',   1299.00),
    (104, 3, '2025-05-05', 'cancelled',  450.00),
    (105, 3, '2025-05-12', 'delivered', 3199.00),
    (106, 4, '2025-05-18', 'pending',    749.25),
    (107, 1, '2025-06-01', 'delivered', 1599.00);

INSERT INTO order_items (item_id, order_id, product, quantity, unit_price) VALUES
    (1001, 101, 'Mechanical Keyboard',         1, 2499.00),
    (1002, 102, 'USB-C Cable',                 3,  299.50),
    (1003, 103, 'Noise Cancelling Headphones', 1, 1299.00),
    (1004, 104, 'Travel Mug',                  1,  450.00),
    (1005, 105, '27-inch Monitor',             1, 3199.00),
    (1006, 106, 'Desk Lamp',                   1,  749.25),
    (1007, 107, 'Wireless Mouse',              2,  799.50);
