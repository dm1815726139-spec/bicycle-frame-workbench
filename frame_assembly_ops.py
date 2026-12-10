"""Execute explicitly model-selected receiver cuts without deleting the tool component."""


def apply_receiver_cuts(parts, labels, envelopes, operations):
    shapes=dict(parts)
    for operation in operations:
        target=labels.get(operation['target'])
        tool=labels.get(operation['tool'])
        if not target or not tool or target==tool or target not in shapes or tool not in shapes:
            raise ValueError('装配切削须分别引用存在且不同的宿主与工具实体。')
        cutter=envelopes.get(tool) if operation.get('use_outer_envelope') else shapes[tool]
        if cutter is None:
            raise ValueError('所选工具没有可验证的管外包络。')
        before=shapes[target]
        after=before.cut(cutter)
        if after.isNull() or not after.isValid() or len(after.Solids)!=1:
            raise ValueError(f'{target} 的装配开孔未形成单一有效实体，请复核接口和操作方向。')
        if before.Volume-after.Volume<=1.e-6:
            raise ValueError(f'{target} 与所选切削体没有正体积相交，未形成安装孔。')
        shapes[target]=after
    return [(name,shapes[name]) for name,_ in parts]
