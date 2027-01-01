import { useForm, Create } from "@refinedev/antd";
import { apiErrorNotification } from "components/b2b/constants";
import { DiscountForm } from "components/discounts/discounts";

import { IDiscount } from "interfaces";

export const DiscountCreate = () => {
    const { formProps, saveButtonProps } = useForm<IDiscount>({
        errorNotification: apiErrorNotification("Could not create the discount"),
    });

    return (
        <Create saveButtonProps={saveButtonProps}>
            <DiscountForm formProps={formProps}></DiscountForm>
        </Create>
    );
};
