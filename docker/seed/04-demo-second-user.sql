-- 演示用第二个账号 + 一笔属于他的订单
-- 目的：让"用户 A 查不到用户 B 的订单"这条隔离能被现场演示出来
INSERT INTO `user` (id, openid, name, phone, sex, avatar, create_time)
VALUES (2, 'demo-openid-li', '李四', '13900139000', '0', '', NOW())
ON DUPLICATE KEY UPDATE name = VALUES(name), phone = VALUES(phone);

INSERT INTO orders (number, status, user_id, address_book_id, order_time, checkout_time,
                    pay_method, pay_status, amount, remark, phone, address, user_name,
                    consignee, delivery_status, pack_amount, tableware_number, tableware_status)
VALUES ('20260920114500002', 5, 2, 1, '2026-09-20 11:45:00', '2026-09-20 11:46:00',
        1, 1, 36.00, '演示订单（属于李四）', '13900139000', '演示地址-李四', '李四',
        '李四', 1, 2, 1, 1)
ON DUPLICATE KEY UPDATE amount = VALUES(amount);

INSERT INTO order_detail (name, image, order_id, dish_id, setmeal_id, dish_flavor, number, amount)
SELECT '演示菜品', '', o.id, NULL, NULL, '', 1, 36.00
FROM orders o
WHERE o.number = '20260920114500002'
  AND NOT EXISTS (SELECT 1 FROM order_detail d WHERE d.order_id = o.id);
