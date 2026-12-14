def steady(a):
    if a == 1:
        return 1
    if a == 2:
        return 2
    if a == 3:
        return 3
    if a == 4:
        return 4
    if a == 5:
        return 5
    if a == 6:
        return 6
    return 0


def grows(a):
    if a == 1:
        return 1
    if a == 2:
        return 2
    if a == 3:
        return 3
    if a == 4:
        return 4
    if a == 5:
        return 5
    if a == 6:
        return 6
    if a == 7:
        return 7
    return 0


def fresh(a):
    for i in a:
        if i == 1 or i == 2:
            return 1
        if i == 3 and a:
            return 2
        while i:
            i -= 1
    return 0


print(steady(1), grows(1), fresh([1]))
