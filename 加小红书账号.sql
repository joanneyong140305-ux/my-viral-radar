-- 加 3 个小红书账号(重复跑不会报错,也不会重复加)
insert into competitors (username, tracker, active, notes) values
  ('5fa4d2f80000000001001610', 'XHS', true, '小红书'),
  ('656764ad0000000020037f4a', 'XHS', true, '小红书'),
  ('641d373b00000000120124fd', 'XHS', true, '小红书')
on conflict do nothing;
